"""The director survives the TMDb plugin's crew cap.

Synthetic payloads only: no network, no database.
"""

import os
import sys
import unittest


repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from app.backend.next_plugins.tmdb import plugin as tmdb


def _crew(count):
    return [{"id": 100 + index, "name": f"Crew {index}", "job": "Grip"} for index in range(count)]


def _series_crew(count):
    return [
        {"id": 100 + index, "name": f"Crew {index}", "jobs": [{"job": "Grip", "episode_count": 1}]}
        for index in range(count)
    ]


class MovieDirectorTests(unittest.TestCase):
    def test_every_director_past_the_crew_limit_is_kept_and_listed_first(self):
        crew = _crew(tmdb.CREW_LIMIT + 10)
        crew += [
            {"id": 1, "name": "First Director", "job": "Director"},
            {"id": 2, "name": "Second Director", "job": "Director"},
        ]

        result = tmdb._credits({"credits": {"crew": crew}})

        self.assertEqual([c["name"] for c in result[:2]], ["First Director", "Second Director"])
        self.assertEqual([c["job"] for c in result[:2]], ["Director", "Director"])
        self.assertEqual([c["sortOrder"] for c in result[:3]], [20, 21, 22])

    def test_the_limit_still_applies_to_everybody_else(self):
        crew = _crew(tmdb.CREW_LIMIT + 10) + [{"id": 1, "name": "Late Director", "job": "Director"}]

        result = tmdb._credits({"credits": {"crew": crew}})

        self.assertEqual(
            [c["name"] for c in result[1:]], [f"Crew {index}" for index in range(tmdb.CREW_LIMIT)]
        )

    def test_a_director_of_photography_gets_no_exemption(self):
        crew = _crew(tmdb.CREW_LIMIT) + [{"id": 1, "name": "Camera", "job": "Director of Photography"}]

        result = tmdb._credits({"credits": {"crew": crew}})

        self.assertNotIn("Camera", [c["name"] for c in result])


class SeriesDirectorTests(unittest.TestCase):
    def test_a_director_past_the_limit_is_kept_as_director(self):
        crew = _series_crew(tmdb.CREW_LIMIT + 10)
        crew.append(
            {
                "id": 1,
                "name": "Show Director",
                "jobs": [{"job": "Executive Producer", "episode_count": 8}, {"job": "Director", "episode_count": 3}],
            }
        )

        result = tmdb._aggregate_credits({"aggregate_credits": {"crew": crew}})

        self.assertEqual((result[0]["name"], result[0]["job"]), ("Show Director", "Director"))
        self.assertEqual(len(result), tmdb.CREW_LIMIT + 1)

    def test_only_the_directors_the_show_names_are_guaranteed_a_place(self):
        crew = _series_crew(tmdb.CREW_LIMIT)
        crew += [
            {"id": index, "name": f"Director {index}", "jobs": [{"job": "Director", "episode_count": 20 - index}]}
            for index in range(8)
        ]

        result = tmdb._aggregate_credits({"aggregate_credits": {"crew": crew}})

        self.assertEqual(
            [c["name"] for c in result if c["job"] == "Director"], [f"Director {index}" for index in range(5)]
        )


if __name__ == "__main__":
    unittest.main()
