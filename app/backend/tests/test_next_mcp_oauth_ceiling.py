"""The capability ceiling of AI apps, pinned.

An OAuth grant never carries a destructive tool, and a new tool cannot appear
unclassified: every name the MCP server may offer has to be listed in
``MCP_TOOL_KINDS`` as read / creates / destructive, and the destructive and
creating sets are pinned here. Adding a tool that deletes or writes therefore
fails this test until somebody changes it on purpose, in review.

Spec: App-Guidance projects/discvault/specs/mcp-oauth-ai-apps.md section 5.
"""

import ast
import os
import pathlib
import sys
import unittest

BACKEND = pathlib.Path(__file__).resolve().parents[1]
APP_ROOT = BACKEND.parent
for path in (str(APP_ROOT.parent), str(BACKEND)):
    if path not in sys.path:
        sys.path.insert(0, path)
os.environ.setdefault("JWT_SECRET", "unit-test-secret-not-for-production")

import next_mcp_oauth as oauth  # noqa: E402
from next_mcp_activity import MCP_TOOL_NAMES  # noqa: E402

# The destructive and the writing tools that exist today. Changing either set
# is a decision about what an AI app may do to somebody's collection.
PINNED_DESTRUCTIVE = {"delete_movie"}
PINNED_CREATES = {"add_movie"}


def advertised_tools() -> dict[str, dict]:
    tree = ast.parse((APP_ROOT / "mcp-server" / "server.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "TOOLS" for t in node.targets):
            return {
                item["name"]: item
                for item in ast.literal_eval(node.value)
            }
    raise AssertionError("TOOLS not found in server.py")


class CeilingTests(unittest.TestCase):
    def test_every_tool_is_classified_and_nothing_else_is(self):
        self.assertEqual(set(oauth.MCP_TOOL_KINDS), set(MCP_TOOL_NAMES))

    def test_kinds_are_known_values(self):
        self.assertLessEqual(set(oauth.MCP_TOOL_KINDS.values()), {"read", "creates", "destructive"})

    def test_destructive_and_creating_sets_are_pinned(self):
        kinds = oauth.MCP_TOOL_KINDS
        self.assertEqual({n for n, k in kinds.items() if k == "destructive"}, PINNED_DESTRUCTIVE)
        self.assertEqual({n for n, k in kinds.items() if k == "creates"}, PINNED_CREATES)

    def test_no_grant_carries_a_destructive_tool(self):
        keys = set(oauth.grant_permission_keys())
        for name in PINNED_DESTRUCTIVE:
            self.assertNotIn(f"mcp.tool.{name}", keys)
        for name in set(MCP_TOOL_NAMES) - PINNED_DESTRUCTIVE:
            self.assertIn(f"mcp.tool.{name}", keys)

    def test_server_annotations_agree_with_the_classification(self):
        """Where the MCP server annotates a tool, the claim must match."""
        for name, tool in advertised_tools().items():
            ann = tool.get("annotations") or {}
            if "destructiveHint" in ann:
                self.assertEqual(bool(ann["destructiveHint"]), oauth.MCP_TOOL_KINDS[name] == "destructive", name)
            if "readOnlyHint" in ann:
                self.assertEqual(bool(ann["readOnlyHint"]), oauth.MCP_TOOL_KINDS[name] == "read", name)


class BridgeBearerTests(unittest.TestCase):
    def test_bridge_only_carries_the_two_credentials_meant_for_it(self):
        source = (APP_ROOT / "mcp-server" / "server.py").read_text(encoding="utf-8")
        self.assertIn('ACCEPTED_BEARER_PREFIXES = ("dvapi_", "dvmcp_")', source)
        self.assertIn("token.startswith(ACCEPTED_BEARER_PREFIXES)", source)


if __name__ == "__main__":
    unittest.main()
