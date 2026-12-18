"""Tests for the overseer spike's pure parts: which tool calls wait for the human, and which board changes wake it.
Run with: python -m unittest discover -s tests -v"""

import json
import os
import sys
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "overseer"))
import gates  # noqa: E402


def board(*tasks):
    return {"kanvas": 1, "title": "t", "groups": [], "tasks": list(tasks)}


def task(id, state, notes=()):
    return {"id": id, "title": id, "state": state, "notes": list(notes)}


class NeedsYouGateTests(unittest.TestCase):
    def gated(self, tool, **inp):
        return gates.needs_you(tool, inp, human_dm="D0TomDM")

    def test_posting_a_pr_for_colleague_review_waits_for_the_human(self):
        self.assertIn("colleague review", self.gated("mcp__claude_ai_Slack__slack_send_message", channel_id="C0EngCode"))

    def test_a_direct_message_to_the_human_goes_ahead(self):
        self.assertIsNone(self.gated("mcp__claude_ai_Slack__slack_send_message", channel_id="D0TomDM"))

    def test_a_direct_message_to_anyone_else_waits_for_the_human(self):
        self.assertIsNotNone(self.gated("mcp__claude_ai_Slack__slack_send_message", channel_id="D0Colleague"))
        self.assertIsNotNone(gates.needs_you("mcp__claude_ai_Slack__slack_send_message", {"channel_id": "D0TomDM"}))

    def test_a_slack_draft_sends_nothing_and_goes_ahead(self):
        self.assertIsNone(self.gated("mcp__claude_ai_Slack__slack_send_message_draft", channel_id="C0EngCode"))

    def test_prod_data_waits_for_the_human(self):
        self.assertIn("prod", self.gated("mcp__riskhub_prod_mysql__mysql_query", sql="select 1"))

    def test_merging_or_force_pushing_waits_for_the_human(self):
        for cmd in ("gh pr merge 12 --squash", "gh -R org/repo pr merge 12", "gh api -X PUT repos/o/r/pulls/12/merge",
                    "git push --force origin main", "git -C ../wt push --force-with-lease origin kv-3",
                    "git push -f origin kv-3", "git push origin +main", "git push origin HEAD:+main",
                    "gh api graphql -f query='mutation { mergePullRequest(input: {}) { clientMutationId } }'"):
            self.assertIsNotNone(self.gated("Bash", command=cmd), cmd)

    def test_editing_the_board_file_by_hand_waits_for_the_human(self):
        self.assertIsNotNone(self.gated("Write", file_path="/x/kanvas.json"))
        for cmd in ("sed -i '' s/todo/done/ kanvas.json", "echo x > kanvas.json", "cp /tmp/b.json kanvas.json",
                    "python3 -c \"open('kanvas.json','w')\"", "cp -f /tmp/b.json kanvas.json", "rm kanvas.json",
                    "git checkout -- kanvas.json", "git restore kanvas.json"):
            self.assertIsNotNone(self.gated("Bash", command=cmd), cmd)

    def test_routine_factory_work_goes_ahead(self):
        for cmd in ("kanvas status", "kanvas note KV-1 hi", "gh pr view 3 --json state",
                    "gh pr edit 3 --add-label queue", "rex window list", "git push origin fix-f",
                    "kanvas status > /tmp/o; cat kanvas.json", "cp kanvas.json /tmp/backup.json"):
            self.assertIsNone(self.gated("Bash", command=cmd), cmd)
        self.assertIsNone(self.gated("Read", file_path="/x/kanvas.json"))


class ToolsetTests(unittest.TestCase):
    """The toolset bounds every tool but Bash, and MCP; the Needs-you regexes guard Bash."""

    def test_tool_search_stays_or_every_mcp_schema_loads_up_front(self):
        # Without ToolSearch the first turn loaded every MCP schema: $1.14 instead of $0.12.
        self.assertIn("ToolSearch", gates.TOOLS)

    def test_it_has_no_file_edit_tools(self):
        for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
            self.assertNotIn(tool, gates.TOOLS)

    def test_only_slack_and_jira_connect_and_an_ask_rule_is_kept(self):
        s = json.loads(gates.settings("Bash(date:*)"))
        self.assertEqual(sorted(u["serverUrl"] for u in s["allowedMcpServers"]),
                         ["https://*.atlassian.com/*", "https://*.slack.com/*"])
        self.assertEqual(s["permissions"], {"ask": ["Bash(date:*)"]})
        self.assertNotIn("permissions", json.loads(gates.settings()))

    def test_the_session_gets_the_toolset_skill_and_allowlist(self):
        # overseer.py needs the SDK (Python 3.10+, uv); a stand-in records the options it builds.
        sdk = types.ModuleType("claude_agent_sdk")
        for name in ("AssistantMessage", "ClaudeSDKClient", "PermissionResultDeny", "ResultMessage", "SystemMessage",
                     "TextBlock", "ToolUseBlock"):
            setattr(sdk, name, object)
        sdk.HookMatcher = sdk.ClaudeAgentOptions = lambda **kw: kw
        with mock.patch.dict(sys.modules, {"claude_agent_sdk": sdk}):
            sys.modules.pop("overseer", None)
            import overseer
            o = overseer.options(ROOT, 1.0, ask_rule="Bash(date:*)", resume="s1")
            sys.modules.pop("overseer", None)
        self.assertEqual(o["tools"], gates.TOOLS)
        self.assertEqual(o["skills"], ["kanvas"])
        self.assertEqual(o["settings"], gates.settings("Bash(date:*)"))
        self.assertEqual(o["resume"], "s1")


class BoardEventTests(unittest.TestCase):
    def test_a_state_change_is_an_event(self):
        events = gates.board_events(board(task("A-1", "todo")), board(task("A-1", "doing")))
        self.assertEqual(events, ["A-1 moved todo -> doing"])

    def test_a_new_question_from_an_agent_is_an_event(self):
        q = {"by": "claude-code", "text": "Question: which repo?"}
        events = gates.board_events(board(task("A-1", "doing")), board(task("A-1", "doing", [q])))
        self.assertEqual(events, ["A-1 asks: which repo?"])

    def test_new_and_removed_tasks_are_events(self):
        events = gates.board_events(board(task("A-1", "done")), board(task("A-2", "proposed")))
        self.assertEqual(events, ["A-2 added as proposed", "A-1 removed"])

    def test_the_overseers_own_change_does_not_wake_it(self):
        mine = {"by": "overseer", "text": "Started by the overseer"}
        new = board(task("A-1", "doing", [mine]))
        self.assertEqual(gates.board_events(board(task("A-1", "todo")), new, me="overseer"), [])
        self.assertEqual(gates.board_events(board(task("A-1", "todo")), new), ["A-1 moved todo -> doing"])

    def test_a_card_it_proposed_itself_does_not_wake_it(self):
        mine = dict(task("A-2", "proposed"), by="overseer")
        self.assertEqual(gates.board_events(board(), board(mine), me="overseer"), [])
        self.assertEqual(gates.board_events(board(), board(dict(mine, by="agent")), me="overseer"),
                         ["A-2 added as proposed"])

    def test_a_move_without_a_note_wakes_it_even_after_its_own_note(self):
        mine = {"by": "overseer", "text": "Started by the overseer"}
        old = board(task("A-1", "doing", [mine]))
        new = board(task("A-1", "todo", [mine]))
        self.assertEqual(gates.board_events(old, new, me="overseer"), ["A-1 moved doing -> todo"])

    def test_an_unchanged_board_wakes_nothing(self):
        b = board(task("A-1", "todo", [{"by": "human", "text": "ok"}]))
        self.assertEqual(gates.board_events(b, b), [])


if __name__ == "__main__":
    unittest.main()
