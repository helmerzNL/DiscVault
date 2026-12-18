"""The import preview states every row of the file, not only the ones it lists.

`actions` and `reviewQueue` stop at a limit, because they are lists a person
reads. The import wizard's two choices -- what to do with films already in the
library, and with titles that look like box sets -- apply to the whole file, so
the preview also returns one compact entry per row (`rowStates`) and every
box-set candidate (`boxSetCandidates`). Without them a choice silently stopped
at row 200 while the import went on to row 5000.
"""

from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import patch


repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if repo_root not in sys.path:
    sys.path.insert(0, repo_root)

from app.backend import next_app


def preview(items, existing_indexes=(), limit=200):
    conflicts = [
        {"index": index, "state": "existing", "match": {"id": f"movie-{index}", "title": items[index - 1]["title"]}}
        for index in existing_indexes
    ]
    with patch.object(next_app, "import_source_conflicts", return_value=conflicts):
        return next_app.import_source_action_preview(
            None,
            plugin_id="import_icollect",
            source={"sourceKind": "icollect_export"},
            items=items,
            limit=limit,
            actor=None,
            include_metadata_suggestions=False,
        )


def title_box_set(title):
    return {
        "title": title,
        "format": "4K UHD",
        "isBoxSet": True,
        "itemType": "box_set",
        "boxSetTitle": title,
        "boxSetProposal": {
            "title": title,
            "boxSetEvidence": {"detectionSource": "title_phrase", "detectionPhrase": "Trilogy", "discCount": 9},
        },
    }


class ImportPreviewRowStateTests(unittest.TestCase):
    def test_every_row_has_a_state_beyond_the_review_limit(self):
        items = [{"title": f"Film {number}", "year": "2001"} for number in range(1, 8)]
        result = preview(items, existing_indexes=(2, 7), limit=3)
        self.assertEqual(len(result["reviewQueue"]), 3)
        self.assertTrue(result["truncated"])
        self.assertEqual([state["index"] for state in result["rowStates"]], [1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(
            [state["action"] for state in result["rowStates"]],
            ["create", "update", "create", "create", "create", "create", "update"],
        )

    def test_row_states_agree_with_the_counts(self):
        items = [{"title": "Alien"}, {"title": ""}, {"title": "Heat"}]
        result = preview(items, existing_indexes=(3,))
        actions = [state["action"] for state in result["rowStates"]]
        self.assertEqual(actions, ["create", "skip", "update"])
        for action in ("create", "update", "skip"):
            self.assertEqual(result["counts"][action], actions.count(action), action)

    def test_a_title_detected_box_set_is_a_candidate_that_needs_confirmation(self):
        items = [{"title": "Alien"}, title_box_set("The Lord of the Rings Trilogy")]
        result = preview(items)
        self.assertEqual([state["boxSet"] for state in result["rowStates"]], [False, True])
        self.assertEqual(len(result["boxSetCandidates"]), 1)
        candidate = result["boxSetCandidates"][0]
        self.assertEqual(candidate["index"], 2)
        self.assertEqual(candidate["title"], "The Lord of the Rings Trilogy")
        self.assertEqual(candidate["detectionPhrase"], "Trilogy")
        self.assertEqual(candidate["discCount"], 9)
        self.assertTrue(candidate["needsConfirmation"])

    def test_a_box_set_the_file_lists_members_for_needs_no_confirmation(self):
        item = title_box_set("Alien Anthology")
        item["boxSetMembers"] = [{"title": "Alien"}, {"title": "Aliens"}]
        result = preview([item])
        self.assertFalse(result["boxSetCandidates"][0]["needsConfirmation"])
        self.assertEqual(result["boxSetCandidates"][0]["memberCount"], 2)


if __name__ == "__main__":
    unittest.main()
