"""The filter builder (next_library_rules.py, filter-builder.js).

What fails quietly is what is pinned here:

* a field that is gone empties the filter, also below a "none of" -- dropping
  the clause would show the whole library as though it matched;
* a missing value is not SQL's third answer: "none of these" is exactly the
  films "at least one of these" left out;
* a condition without a value is refused, never skipped;
* the match and the choices on offer stay inside what the viewer may see;
* every field in the catalogue is SQL that runs, on an empty library too.
"""

import json
import os
import re
import subprocess
import sys
import unittest
import uuid
from datetime import date, timedelta

try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb
except ModuleNotFoundError:
    psycopg = None
    dict_row = None
    Jsonb = None

BACKEND_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
APP_DIR = os.path.abspath(os.path.join(BACKEND_DIR, ".."))
MODULE_PATH = os.path.join(APP_DIR, "frontend", "js", "filter-builder.js")

if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import next_library_rules as rules  # noqa: E402
from next_common import NextApiError  # noqa: E402
from next_static import NEXT_SCRIPT_ASSETS  # noqa: E402

DATABASE_URL = os.environ.get("DATABASE_URL")


def _read(path: str) -> str:
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


UI = _read(os.path.join(BACKEND_DIR, "next_views_ui.py"))
JS = _read(MODULE_PATH)


def _node(body: str):
    script = f"const m = require({json.dumps(MODULE_PATH)}); console.log(JSON.stringify((() => {{ {body} }})()));"
    done = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(done.stdout)


def rule(field, op, value=None):
    return {"field": field, "op": op, "value": value}


def group(match, *children):
    return {"match": match, "rules": list(children)}


class BuilderInThePageTests(unittest.TestCase):
    def test_the_module_is_served_and_precached(self):
        self.assertIn("filter-builder.js", NEXT_SCRIPT_ASSETS)
        self.assertIn('<script src="/api/next/app/js/filter-builder.js" defer></script>', UI)
        self.assertIn("/api/next/app/js/filter-builder.js", _read(os.path.join(APP_DIR, "frontend", "service-worker.js")))

    def test_a_condition_without_a_value_is_not_complete(self):
        cases = [
            rule("title", "contains", " "), rule("format", "any", []), rule("year", "between", ["1999", ""]),
            rule("title", "contains", "alien"), rule("format", "any", ["DVD"]), rule("year", "between", [1, 2]),
            rule("watched", "is", False), rule("year", "gte", 0), rule("notes", "unset"),
        ]
        self.assertEqual(
            _node(f"return {json.dumps(cases)}.map(m.isComplete);"),
            [False, False, False, True, True, True, True, True, True],
        )

    def test_empty_groups_are_left_out_of_what_is_saved(self):
        tree = group("all", rule("year", "gte", 1), group("none", group("any")), group("any", rule("year", "lte", 9)))
        self.assertEqual(
            _node(f"return m.prune({json.dumps(tree)});"),
            group("all", rule("year", "gte", 1), group("any", rule("year", "lte", 9))),
        )

    def test_wrapping_and_dissolving_a_group_are_each_others_reverse(self):
        tree = group("all", rule("year", "gte", 1), rule("year", "lte", 9))
        wrapped = _node(f"const t = {json.dumps(tree)}; m.wrap(t, [1]); return t;")
        self.assertEqual(wrapped["rules"][1], group("any", rule("year", "lte", 9)))
        self.assertEqual(_node(f"const t = {json.dumps(wrapped)}; m.unwrap(t, [1]); return t;"), tree)

    def test_another_operator_keeps_a_value_that_still_fits(self):
        def change(field_type, condition, op):
            return _node(
                f"const c = {json.dumps(condition)}; m.changeOperator(c, {{type: {json.dumps(field_type)}}}, {json.dumps(op)}); return c.value;"
            )

        self.assertEqual(change("number", rule("year", "gte", "1999"), "between"), ["1999", ""])
        self.assertEqual(change("number", rule("year", "between", ["1999", "2005"]), "lte"), "1999")
        self.assertEqual(change("choice", rule("format", "any", ["DVD"]), "none"), ["DVD"])
        self.assertEqual(change("date", rule("added", "gte", "2026-01-01"), "last_days"), 30)
        self.assertEqual(change("date", rule("added", "last_days", 30), "gte"), "")

    def test_all_of_is_not_offered_where_it_can_never_be_true(self):
        operators = json.dumps(rules.OPERATORS)
        self.assertNotIn("all", _node(f"return m.operatorsFor({{type: 'choice', multi: false}}, {operators});"))
        self.assertIn("all", _node(f"return m.operatorsFor({{type: 'choice', multi: true}}, {operators});"))

    def test_every_operator_and_label_has_words(self):
        labels = JS[JS.index("function operatorLabel") : JS.index("function choiceLabel")]
        for operators in rules.OPERATORS.values():
            for op in operators:
                self.assertIn(f"{op}: [", labels)
        words = json.loads(_read(os.path.join(APP_DIR, "frontend", "i18n", "next", "en-US.json")))
        for field in rules._builtin_fields("me"):
            self.assertIn(field.label_key, words, field.key)
        for key in re.findall(r'"(rules\.\w+)"', JS):
            self.assertIn(key, words)

    def test_the_page_never_shows_the_library_while_an_answer_is_missing(self):
        # No builder yet, or no answer yet, is "nothing matches".
        self.assertIn('return Boolean(builder) && builder.matchingIds(rules).has(String(movie?.id || ""));', UI)
        self.assertIn("return entry.ids || NOTHING;", JS)

    def test_an_old_filter_is_never_shown_as_no_filter(self):
        # Until it is written as a tree, and when that fails, nothing matches.
        block = UI[UI.index("function hasOldFilterClauses(") : UI.index("function filterRuleConditionCount(")]
        body = f"""{block}
          const old = (value) => Boolean(normalizeAdvancedSearch(value).old);
          const rules = {{match: "all", rules: [{{field: "year", op: "gte", value: 1}}]}};
          return [
            old({{}}), old({{yearFrom: "", personal: "any", scoreAvailability: "all", tags: [], custom: {{}}, tagMatch: "all"}}),
            old({{rules}}), old({{rules, previous: {{yearFrom: "1980"}}}}),
            old({{yearFrom: "1980"}}), old({{scoreFrom: "0"}}), old({{crew: "any"}}), old({{tags: ["x"]}}), old({{rules, digital: "none"}}),
            normalizeAdvancedSearch(normalizeAdvancedSearch({{yearFrom: "1980"}})).old,
            normalizeAdvancedSearch({{rules}}).rules === rules,
          ];"""
        self.assertEqual(
            _node(body), [False, False, False, False, True, True, True, True, True, {"yearFrom": "1980"}, True]
        )
        predicate = UI[UI.index("function movieMatchesAdvancedSearch(") :]
        self.assertLess(predicate.index("if (filters.old) return false;"), predicate.index("return filters.location"))


#: What the server lists for the fields whose conversion depends on it.
FIELDS = {
    "watchlist": {}, "digital": {"options": [{"value": "p1", "label": "Living room Plex"}, {"value": "j1", "label": "Jellyfin"}]},
    "custom:shelf": {"type": "text"}, "custom:both": {"type": "number"}, "container:both": {"type": "number"},
    "container:signed": {"type": "boolean"}, "custom:state": {"type": "choice"},
}


class OldFilterTests(unittest.TestCase):
    """The flat filters of the old Advanced panel, written as a tree."""

    def _tree(self, old, fields=None):
        listed = json.dumps(list((FIELDS if fields is None else fields).items()))
        return _node(f"return m.treeFromOldFilters({json.dumps(old)}, new Map({listed}));")

    def _rules(self, old, fields=None):
        tree = self._tree(old, fields)
        self.assertEqual(tree["match"], "all")
        return tree["rules"]

    def test_every_clause_comes_back_in_the_tree(self):
        cases = [
            ({"yearFrom": "1980", "yearTo": "1999"}, [rule("year", "gte", "1980"), rule("year", "lte", "1999")]),
            ({"crew": " Nolan "}, [rule("person", "contains", "Nolan")]),
            ({"scoreAvailability": "with"}, [rule("score", "set")]),
            ({"digital": "digital"}, [rule("digital", "set")]),
            ({"digital": "none"}, [rule("digital", "unset")]),
            ({"digital": "plex"}, [rule("digital", "any", ["p1"])]),
            ({"artwork": "missingPoster"}, [rule("has_poster", "is", False)]),
            ({"artwork": "missingBackdrop"}, [rule("has_backdrop", "is", False)]),
            ({"artwork": "completeArtwork"}, [rule("has_poster", "is", True), rule("has_backdrop", "is", True)]),
            ({"personal": "watchlist"}, [rule("watchlist", "is", True)]),
            ({"personal": "watched"}, [rule("watched", "is", True)]),
            ({"personal": "onloan"}, [rule("on_loan", "is", True)]),
            ({"personal": "tagged"}, [rule("tag", "set")]),
            ({"personal": "rated"}, [rule("my_rating", "set")]),
            ({"personal": "unrated"}, [rule("my_rating", "unset")]),
            ({"personal": "unlisted"}, [group("none", rule("watchlist", "is", True), rule("watched", "is", True))]),
            ({"tag": "t1"}, [rule("tag", "any", ["t1"])]),
            ({"tags": ["t1", "t2", "t1"]}, [rule("tag", "any", ["t1", "t2"])]),
            ({"tags": ["t1", "t2"], "tagMatch": "all"}, [rule("tag", "all", ["t1", "t2"])]),
            ({"itemType": "container"}, [rule("container_type", "set")]),
            ({"itemType": "box_set"}, [rule("container_type", "any", ["box_set"])]),
            ({"location": "l1"}, [rule("location", "any", ["l1"])]),
            ({"originCountry": "nl", "originalLanguage": "ZH-Hans"},
             [rule("origin_country", "any", ["NL"]), rule("original_language", "any", ["zh-Hans"])]),
        ]
        for old, expected in cases:
            with self.subTest(old=old):
                self.assertEqual(self._rules(old), expected)

    def test_scores_and_votes_keep_their_meaning(self):
        # A comma is a decimal in a score and a thousand in a count; a bound off
        # the scale is moved onto it, and zero is a question, not an empty box.
        self.assertEqual(self._rules({"scoreFrom": "7,5", "scoreTo": "20"}), [rule("score", "gte", "7.5"), rule("score", "lte", "10")])
        self.assertEqual(self._rules({"minVotes": "1.500"}), [rule("votes", "gte", "1500")])
        self.assertEqual(self._rules({"scoreFrom": "0", "minVotes": "0"}), [rule("score", "gte", "0"), rule("votes", "gte", "0")])
        # "Without a score" left the bounds next to it unused.
        self.assertEqual(self._rules({"scoreAvailability": "without", "scoreFrom": "8", "minVotes": "9"}), [rule("score", "unset")])

    def test_what_is_gone_stays_a_condition(self):
        # Left out, the filter would show the whole library.
        self.assertEqual(self._rules({"digital": "jellyfin"}, {"watchlist": {}, "digital": {}}), [rule("digital", "any", ["jellyfin"])])
        self.assertEqual(self._rules({"tags": ["deleted"]}), [rule("tag", "any", ["deleted"])])
        self.assertEqual(self._rules({"custom": {"gone": {"op": "unset"}}}), [rule("custom:gone", "unset")])

    def test_a_custom_field_asks_the_film_or_its_container(self):
        def custom(**clauses):
            return self._rules({"custom": clauses})

        self.assertEqual(custom(shelf="A3"), [rule("custom:shelf", "is", "A3")])
        self.assertEqual(custom(state={"op": "is", "value": "ripped"}), [rule("custom:state", "any", ["ripped"])])
        self.assertEqual(custom(signed={"op": "is", "value": "false"}), [rule("container:signed", "is", False)])
        self.assertEqual(
            custom(both={"op": "gte", "value": "3"}),
            [group("any", rule("custom:both", "gte", "3"), rule("container:both", "gte", "3"))],
        )
        # Every container without a value would bring in all of its films.
        self.assertEqual(custom(both={"op": "unset"}), [rule("custom:both", "unset")])

    def test_a_tree_next_to_the_old_filters_is_kept(self):
        any_of = group("any", rule("year", "gte", 2005), rule("year", "lte", 1995))
        self.assertEqual(self._rules({"yearFrom": "1990", "rules": any_of}), [rule("year", "gte", "1990"), any_of])
        self.assertEqual(self._rules({"rules": group("all", rule("title", "set")), "crew": "x"}), [rule("person", "contains", "x"), rule("title", "set")])

    def test_what_asked_nothing_is_no_filter(self):
        self.assertIsNone(self._tree({"itemType": "movie"}))
        # Without accounts there are no lists to be on.
        self.assertIsNone(self._tree({"personal": "unlisted"}, {"title": {}}))


class TreeShapeTests(unittest.TestCase):
    def setUp(self):
        self.fields = {field.key: field for field in rules._builtin_fields(None)}

    def _refused(self, tree):
        with self.assertRaises(NextApiError) as caught:
            rules.compile_rules(tree, self.fields)
        self.assertEqual(caught.exception.status_code, 400)

    def test_what_is_not_a_question_is_refused(self):
        for tree in (
            None, [], {}, group("all"), group("some", rule("year", "gte", 1)), group("all", "year"),
            group("all", group("any"), group("none")),
            group("all", rule("year", "contains", "19")), group("all", rule("year", "gte", "")),
            group("all", rule("year", "gte", "nan")), group("all", rule("year", "gte", True)),
            group("all", rule("title", "contains", "")), group("all", rule("title", "contains", "x" * 201)),
            group("all", rule("format", "any", [])), group("all", rule("format", "any", [{}])),
            group("all", rule("added", "gte", "31-12-2026")), group("all", rule("added", "last_days", -1)),
            group("all", rule("has_poster", "is", "yes")), group("all", rule("year", "between", [1999])),
        ):
            with self.subTest(tree=tree):
                self._refused(tree)

    def test_depth_and_size_have_a_limit(self):
        deep = rule("year", "gte", 1)
        for _ in range(rules.MAX_DEPTH + 1):
            deep = group("all", deep)
        self._refused(deep)
        self._refused(group("any", *[rule("year", "gte", 1)] * (rules.MAX_CONDITIONS + 1)))

    def test_values_are_parameters_and_never_sql(self):
        nasty = "'; DROP TABLE movies; --"
        sql, params = rules.compile_rules(
            group("all", rule("title", "contains", nasty), rule("format", "any", [nasty])), self.fields
        )
        self.assertNotIn("DROP", sql)
        self.assertEqual(params, [nasty, [nasty]])

    def test_an_unknown_field_is_named(self):
        with self.assertRaises(rules.UnknownRuleFields) as caught:
            rules.compile_rules(group("none", rule("custom:gone", "any", ["x"]), rule("year", "gte", 1)), self.fields)
        self.assertEqual(caught.exception.keys, ["custom:gone"])

    def test_a_saved_filter_is_checked_for_shape_only(self):
        kept = rules.clean_smart_filter("smart_1", {"name": "  Mijn   filter ", "filters": {"rules": {"later": 1}}, "onlyNew": True})
        self.assertEqual(kept, {"id": "smart_1", "name": "Mijn filter", "filters": {"rules": {"later": 1}}})
        for filter_id, body in (
            ("a/b", {"name": "x", "filters": {}}), ("a", {"name": " ", "filters": {}}), ("a", {"name": "x"}),
            ("a", {"name": "x", "filters": {"x": "y" * rules.MAX_SMART_FILTER_BYTES}}),
        ):
            with self.assertRaises(NextApiError):
                rules.clean_smart_filter(filter_id, body)


@unittest.skipUnless(DATABASE_URL and psycopg is not None, "PostgreSQL test database is not configured")
class MatchingTests(unittest.TestCase):
    def setUp(self):
        # Everything is rolled back: nothing is left behind.
        self.db = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.tag = uuid.uuid4().hex[:8]
        self.me, self.other = self._user("me"), self._user("other")
        self.names = {}
        self._film("alien", title="Alien", year="1979", format="4K UHD + Blu-ray", rating="8,2", notes="Van Ripley",
                   purchase_date=date(2025, 6, 1), purchase_price=20)
        self._film("aliens", title="Aliens", year="1986", format="Blu-ray Disc", rating="N/A", original_title="ALIENS 2")
        self._film("empty", title="Zonder iets")
        self._specs("alien", audio_tracks=[{"languageCode": "EN", "codec": "truehd"}, {"languageCode": "de", "codec": "dts"}],
                    subtitles=[{"languageCode": "nl"}])
        self._specs("aliens", audio_tracks=[{"languageCode": "en", "codec": "dts"}], subtitles={"not": "a list"})

    def _user(self, name):
        return self.db.execute(
            "INSERT INTO users (username) VALUES (%s) RETURNING id", (f"rules-{name}-{self.tag}",)
        ).fetchone()["id"]

    def _film(self, name, **columns):
        columns["public_id"] = f"rules-{name}-{self.tag}"
        keys = ", ".join(columns)
        film = self.db.execute(
            f"INSERT INTO movies ({keys}) VALUES ({', '.join(['%s'] * len(columns))}) RETURNING id", list(columns.values())
        ).fetchone()["id"]
        self.names[str(film)] = name
        return film

    def _id(self, name):
        return next(key for key, value in self.names.items() if value == name)

    def _specs(self, name, **columns):
        self.db.execute(
            f"INSERT INTO movie_technical_specs (movie_id, {', '.join(columns)}) VALUES (%s, {', '.join(['%s'] * len(columns))})",
            [self._id(name), *[Jsonb(value) for value in columns.values()]],
        )

    def _mine(self):
        return "m.id = ANY(%s::uuid[])", [list(self.names)]

    def _match(self, tree, user=None):
        fields = rules.rule_fields(self.db, user or self.me)
        found = rules.matching_movie_ids(self.db, tree, fields, visibility=self._mine())
        return sorted(self.names[film] for film in found)

    def _one(self, field, op, value=None, **options):
        return self._match(group("all", rule(field, op, value)), **options)

    def _custom(self, field_type, applies_to="{movie}", options=()):
        key = f"rules_{field_type}_{self.tag}"
        field = self.db.execute(
            "INSERT INTO custom_field_definitions (key, name, field_type, options, applies_to) VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (key, f"Mijn {field_type}", field_type, Jsonb(list(options)), applies_to),
        ).fetchone()["id"]
        return key, field

    def test_every_field_runs_with_every_operator(self):
        for field_type in ("text", "number", "date", "boolean", "select"):
            self._custom(field_type, "{movie,container}", [{"key": "a", "label": "A"}] if field_type == "select" else ())
        values = {
            "text": "a", "choice": ["a"], "number": 1, "date": "2026-01-01", "boolean": True,
        }
        fields = rules.rule_fields(self.db, self.me)
        self.assertEqual(sum(key.startswith(("custom:", "container:")) and self.tag in key for key in fields), 10)
        tried = []
        for field in fields.values():
            for op in rules.OPERATORS[field.type]:
                value = values[field.type]
                value = [value, value] if op == "between" else 7 if op == "last_days" else value
                with self.subTest(field=field.key, op=op):
                    self._one(field.key, op, value)
            tried.append(rule(field.key, "set"))
        # All of them in one question, which is also what the group code joins.
        self.assertEqual(self._match(group("any", *tried)), ["alien", "aliens", "empty"])

    def test_choices_run_and_stay_inside_what_is_visible(self):
        fields = rules.rule_fields(self.db, self.me)
        offered = {entry["key"]: entry for entry in rules.field_payload(self.db, fields, visibility=self._mine())}
        self.assertEqual({o["value"] for o in offered["format"]["options"]}, {"4K UHD", "4K UHD + Blu-ray", "Blu-ray"})
        self.assertEqual({o["value"] for o in offered["audio_language"]["options"]}, {"de", "en"})
        self.assertTrue(offered["media_type"]["hidden"])  # everything is a film: nothing to choose
        nothing = rules.field_payload(self.db, fields, visibility=("FALSE", []))
        self.assertEqual([entry["key"] for entry in nothing if entry.get("options") and not entry["key"].startswith(("custom:", "container:"))], [])

    def test_text_number_and_date(self):
        self.assertEqual(self._one("title", "contains", "ALIEN"), ["alien", "aliens"])
        self.assertEqual(self._one("title", "is", "alien"), ["alien"])
        self.assertEqual(self._one("title", "starts", "aliens"), ["aliens"])
        self.assertEqual(self._one("title", "contains", "%"), [])
        self.assertEqual(self._one("year", "between", [1990, 1980]), ["aliens"])
        self.assertEqual(self._one("score", "gte", "8,1"), ["alien"])  # "N/A" is no score, not an error
        self.assertEqual(self._one("purchase_date", "between", ["2025-01-01", "2025-12-31"]), ["alien"])
        self.assertEqual(self._one("added", "last_days", 1), ["alien", "aliens", "empty"])
        self.assertEqual(self._one("purchase_price", "unset"), ["aliens", "empty"])

    def test_a_set_with_both_discs_answers_to_both(self):
        self.assertEqual(self._one("format", "any", ["Blu-ray"]), ["alien", "aliens"])
        self.assertEqual(self._one("format", "any", ["4K UHD"]), ["alien"])
        self.assertEqual(self._one("format", "any", ["4K UHD + Blu-ray"]), ["alien"])

    def test_several_values_of_one_field(self):
        self.assertEqual(self._one("audio_language", "any", ["de", "fr"]), ["alien"])
        self.assertEqual(self._one("audio_language", "all", ["de", "en"]), ["alien"])
        self.assertEqual(self._one("audio_language", "none", ["de"]), ["aliens", "empty"])

    def test_not_is_the_exact_opposite_also_without_a_value(self):
        for condition in (
            rule("year", "gte", 1980), rule("notes", "contains", "ripley"), rule("subtitle_language", "any", ["nl"]),
            rule("purchase_date", "gte", "2020-01-01"), rule("watched", "is", True),
        ):
            with self.subTest(condition=condition):
                yes, no = self._match(group("any", condition)), self._match(group("none", condition))
                self.assertEqual(sorted(yes + no), ["alien", "aliens", "empty"])

    def test_groups_inside_groups(self):
        tree = group(
            "all",
            rule("title", "contains", "alien"),
            group("any", rule("year", "lte", 1980), rule("audio_codec", "any", ["dts"])),
            group("none", rule("subtitle_language", "any", ["nl"]), group("any")),
        )
        self.assertEqual(self._match(tree), ["aliens"])

    def test_what_is_personal_is_the_viewers_own(self):
        self.db.execute(
            "INSERT INTO watch_history (user_id, movie_id, watched_at) VALUES (%s, %s, now())", (self.me, self._id("alien"))
        )
        self.assertEqual(self._one("watched", "is", True), ["alien"])
        self.assertEqual(self._one("watched", "is", True, user=self.other), [])
        self.assertEqual(self._one("watch_count", "is", 0), ["aliens", "empty"])
        self.assertNotIn("watched", rules.rule_fields(self.db, None))

    def test_a_place_counts_for_what_is_stored_below_it(self):
        ids = {}
        for name, parent in (("room", None), ("cabinet", "room"), ("shelf", "cabinet")):
            ids[name] = self.db.execute(
                "INSERT INTO locations (public_id, name, qr_token, parent_id) VALUES (%s, %s, %s, %s) RETURNING id",
                (f"{name}-{self.tag}", name, f"qr-{name}-{self.tag}", ids.get(parent)),
            ).fetchone()["id"]
        self.db.execute("UPDATE movies SET location_id=%s WHERE id=%s", (ids["shelf"], self._id("alien")))
        for name in ids:
            self.assertEqual(self._one("location", "any", [str(ids[name])]), ["alien"])
        self.assertEqual(rules._location_labels(self.db)[str(ids["shelf"])], "room / cabinet / shelf")

    def test_an_archived_custom_field_keeps_filtering(self):
        key, field = self._custom("number")
        self.db.execute(
            "INSERT INTO movie_custom_field_values (movie_id, field_id, value_number) VALUES (%s, %s, 12.5)",
            (self._id("aliens"), field),
        )
        self.db.execute("UPDATE custom_field_definitions SET archived_at=now() WHERE id=%s", (field,))
        self.assertEqual(self._one(f"custom:{key}", "gte", 12), ["aliens"])
        offered = rules.field_payload(self.db, rules.rule_fields(self.db, self.me), visibility=self._mine())
        self.assertTrue(next(entry for entry in offered if entry["key"] == f"custom:{key}")["archived"])

    def test_several_choices_are_asked_one_by_one_and_money_as_a_number(self):
        options = [{"key": "atmos", "label": "Dolby Atmos"}, {"key": "dtsx", "label": "DTS:X"}, {"key": "auro", "label": "Auro"}]
        key, field = self._custom("multiselect", options=options)
        money, cost = self._custom("currency")
        for name, text, amount in (("alien", "atmos dtsx", 3.95), ("aliens", "dtsx", 12)):
            self.db.execute(
                "INSERT INTO movie_custom_field_values (movie_id, field_id, value_text) VALUES (%s, %s, %s)",
                (self._id(name), field, text),
            )
            self.db.execute(
                "INSERT INTO movie_custom_field_values (movie_id, field_id, value_number) VALUES (%s, %s, %s)",
                (self._id(name), cost, amount),
            )
        self.assertEqual(self._one(f"custom:{key}", "any", ["atmos"]), ["alien"])
        self.assertEqual(sorted(self._one(f"custom:{key}", "any", ["atmos", "dtsx"])), ["alien", "aliens"])
        # Both at once is only true of the film that has both.
        self.assertEqual(self._one(f"custom:{key}", "all", ["atmos", "dtsx"]), ["alien"])
        self.assertEqual(self._one(f"custom:{key}", "none", ["atmos"]), ["aliens", "empty"])
        self.assertEqual(self._one(f"custom:{key}", "unset", None), ["empty"])
        self.assertEqual(self._one(f"custom:{money}", "gte", 10), ["aliens"])
        offered = {
            entry["key"]: entry
            for entry in rules.field_payload(self.db, rules.rule_fields(self.db, self.me), visibility=self._mine())
        }
        # "Has all of" is offered, which a single choice list never is.
        self.assertTrue(offered[f"custom:{key}"]["multi"])
        self.assertEqual((offered[f"custom:{key}"]["type"], offered[f"custom:{money}"]["type"]), ("choice", "number"))

    def test_a_field_of_the_box_set_reaches_the_films_in_it(self):
        key, field = self._custom("date", "{container}")
        box = self.db.execute(
            "INSERT INTO containers (public_id, container_type, title) VALUES (%s, 'box_set', %s) RETURNING id",
            (f"rules-box-{self.tag}", f"Alien Anthology {self.tag}"),
        ).fetchone()["id"]
        self.db.execute("INSERT INTO container_movies (container_id, movie_id) VALUES (%s, %s)", (box, self._id("alien")))
        self.db.execute(
            "INSERT INTO container_custom_field_values (container_id, field_id, value_date) VALUES (%s, %s, %s)",
            (box, field, date.today() - timedelta(days=3)),
        )
        self.assertEqual(self._one(f"container:{key}", "last_days", 7), ["alien"])
        self.assertEqual(self._one("container", "contains", "anthology"), ["alien"])
        self.assertEqual(self._one("container_type", "any", ["box_set"]), ["alien"])
        hidden = rules.rule_fields(self.db, self.me, container_visibility=("FALSE", []))
        tree = group("all", rule(f"container:{key}", "last_days", 7))
        self.assertEqual(rules.matching_movie_ids(self.db, tree, hidden, visibility=self._mine()), [])

    def test_a_question_about_containers_is_answered_with_them(self):
        key, field = self._custom("text", "{container}")
        boxes = [
            self.db.execute(
                "INSERT INTO containers (public_id, container_type, title) VALUES (%s, %s, %s) RETURNING id",
                (f"rules-{name}-{self.tag}", kind, f"{name} {self.tag}"),
            ).fetchone()["id"]
            for name, kind in (("full", "box_set"), ("empty", "vault"), ("blank", "vault"))
        ]
        self.db.execute("INSERT INTO container_movies (container_id, movie_id) VALUES (%s, %s)", (boxes[0], self._id("alien")))
        for box in boxes[:2]:
            self.db.execute(
                "INSERT INTO container_custom_field_values (container_id, field_id, value_text) VALUES (%s, %s, 'steel')", (box, field)
            )
        fields = rules.rule_fields(self.db, self.me, container_visibility=("TRUE", []))

        def ask(tree, seen=("TRUE", [])):
            self.assertTrue(rules.asks_about_containers(tree, fields))
            found, films = rules.matching_containers(
                self.db, tree, fields, visibility=self._mine(), container_visibility=seen
            )
            return {str(box) for box in found} & {str(box) for box in boxes}, [str(film) for film in films]

        # The empty one is part of the answer, and "no value" is about them and
        # not about every film that is in none.
        steel = group("all", rule(f"container:{key}", "contains", "STEEL"))
        self.assertEqual(ask(steel), ({str(boxes[0]), str(boxes[1])}, [str(self._id("alien"))]))
        self.assertEqual(ask(group("all", rule(f"container:{key}", "unset")))[0], {str(boxes[2])})
        both = group("all", rule(f"container:{key}", "set"), rule("container_type", "any", ["vault"]))
        self.assertEqual(ask(both), ({str(boxes[1])}, []))
        self.assertEqual(ask(steel, ("FALSE", [])), (set(), []))
        # Next to something only a film has, or without a field of theirs, films
        # are the answer.
        for tree in (group("all", *steel["rules"], rule("year", "gte", 1)), group("all", rule("container_type", "set"))):
            self.assertFalse(rules.asks_about_containers(tree, fields))

    def test_smart_filters_belong_to_one_account(self):
        first = {"id": "a", "name": "A", "filters": {"yearFrom": "1980"}}
        rules.save_smart_filter(self.db, self.me, first)
        rules.save_smart_filter(self.db, self.me, {"id": "b", "name": "B", "filters": {}})
        # A browser that brings its old filters never overwrites the account's.
        rules.save_smart_filter(self.db, self.me, {"id": "a", "name": "Oud", "filters": {}}, only_new=True)
        self.assertEqual([entry["name"] for entry in rules.list_smart_filters(self.db, self.me)], ["A", "B"])
        rules.save_smart_filter(self.db, self.me, {**first, "name": "A2"})
        self.assertEqual([entry["name"] for entry in rules.list_smart_filters(self.db, self.me)], ["A2", "B"])
        self.assertEqual(rules.list_smart_filters(self.db, self.other), [])
        self.assertEqual([entry["id"] for entry in rules.delete_smart_filter(self.db, self.me, "a")], ["b"])


if __name__ == "__main__":
    unittest.main()
