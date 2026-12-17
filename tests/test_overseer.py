"""Tests for the overseer spike's pure parts: which tool calls wait for the human, and which board changes wake it.
Run with: python -m unittest discover -s tests -v"""

import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "overseer"))
import gates  # noqa: E402


def board(*tasks):
    return {"kanvas": 1, "title": "t", "groups": [], "tasks": list(tasks)}


def task(id, state, notes=()):
    return {"id": id, "title": id, "state": state, "notes": list(notes)}


class NeedsYouGateTests(unittest.TestCase):
    def gated(self, tool, **inp):
        return gates.needs_you(tool, inp)

    def test_posting_a_pr_for_colleague_review_waits_for_the_human(self):
        self.assertIn("colleague review", self.gated("mcp__claude_ai_Slack__slack_send_message", channel_id="C0EngCode"))

    def test_a_direct_message_to_the_human_goes_ahead(self):
        self.assertIsNone(self.gated("mcp__claude_ai_Slack__slack_send_message", channel_id="D0TomDM"))

    def test_prod_data_waits_for_the_human(self):
        self.assertIn("prod", self.gated("mcp__riskhub_prod_mysql__mysql_query", sql="select 1"))

    def test_merging_or_force_pushing_waits_for_the_human(self):
        self.assertIsNotNone(self.gated("Bash", command="gh pr merge 12 --squash"))
        self.assertIsNotNone(self.gated("Bash", command="git push --force origin main"))

    def test_editing_the_board_file_by_hand_waits_for_the_human(self):
        self.assertIsNotNone(self.gated("Write", file_path="/x/kanvas.json"))
        self.assertIsNotNone(self.gated("Bash", command="sed -i '' s/todo/done/ kanvas.json"))

    def test_routine_factory_work_goes_ahead(self):
        for cmd in ("kanvas status", "kanvas note KV-1 hi", "gh pr view 3 --json state",
                    "gh pr edit 3 --add-label queue", "rex window list"):
            self.assertIsNone(self.gated("Bash", command=cmd), cmd)
        self.assertIsNone(self.gated("Read", file_path="/x/kanvas.json"))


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

    def test_an_unchanged_board_wakes_nothing(self):
        b = board(task("A-1", "todo", [{"by": "human", "text": "ok"}]))
        self.assertEqual(gates.board_events(b, b), [])


if __name__ == "__main__":
    unittest.main()
