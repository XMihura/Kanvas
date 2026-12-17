"""Tests for hooks/kanvas_hook.py, the Claude Code hook that puts AskUserQuestion on the board."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import kanvas  # noqa: E402

HOOK = os.path.join(ROOT, "hooks", "kanvas_hook.py")
QUESTIONS = [
    {"question": "Which colour?", "header": "Colour", "multiSelect": False,
     "options": [{"label": "Red", "description": "Warm"}, {"label": "Blue"}]},
    {"question": "Which extras?", "header": "Extras", "multiSelect": True,
     "options": [{"label": "Nuts"}, {"label": "Cream"}]},
]


class HookTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="kanvas-hook-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.project = os.path.join(self.dir, "project", "repo")
        os.makedirs(self.project)
        self.board = os.path.join(self.dir, "project", "kanvas.json")
        board = kanvas.new_board("Test")
        board["tasks"] = [{"id": "T-01", "title": "Work", "state": "doing", "deps": [], "notes": []}]
        with open(self.board, "w", encoding="utf-8", newline="\n") as f:
            f.write(kanvas.dumps(board))
        # The hook runs as a lone copy, as it is installed, with the fork's CLI standing in for `kanvas`.
        self.hook = os.path.join(self.dir, "hooks", "kanvas_hook.py")
        os.makedirs(os.path.dirname(self.hook))
        shutil.copy(HOOK, self.hook)
        self.env = dict(os.environ, KANVAS_HOOK_STATE=os.path.join(self.dir, "state"),
                        KANVAS_HOOK_TIMEOUT="5", KANVAS_HOOK_POLL="0.05",
                        KANVAS_HOOK_CLI=f'"{sys.executable}" "{os.path.join(ROOT, "kanvas.py")}"')
        self.env.pop("KANVAS_BOARD", None)

    def run_hook(self, event):
        event.setdefault("session_id", "s1")
        event.setdefault("cwd", self.project)
        return subprocess.run([sys.executable, self.hook], input=json.dumps(event), capture_output=True,
                              text=True, env=self.env, timeout=30)

    def bash(self, command):
        return self.run_hook({"hook_event_name": "PostToolUse", "tool_name": "Bash",
                              "tool_input": {"command": command}})

    def ask(self):
        return self.run_hook({"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion",
                              "tool_input": {"questions": QUESTIONS}})

    def notes(self):
        return kanvas.load_board(self.board)["tasks"][0]["notes"]

    def reply_later(self, note):
        """Append `note` to T-01 once the question is on the board, as the browser would."""
        def run():
            deadline = time.time() + 10
            while time.time() < deadline:
                if any("ask" in n for n in self.notes()):
                    kanvas.mutate(self.board, lambda b: b["tasks"][0]["notes"].append(note))
                    return
                time.sleep(0.02)
        t = threading.Thread(target=run)
        t.start()
        self.addCleanup(t.join)

    def test_answer_from_board_resumes_with_answers(self):
        self.bash("cd repo && kanvas start T-01 -m 'Plan: x'")
        self.reply_later({"at": "2026-12-17T12:00:00Z", "by": "human", "text": "Red",
                          "answer": {"Which colour?": "Red", "Which extras?": ["Nuts", "Cream"]}})
        out = self.ask()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), {"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "allow",
            "updatedInput": {"questions": QUESTIONS,
                             "answers": {"Which colour?": "Red", "Which extras?": "Nuts, Cream"}}}})
        self.assertEqual(self.notes()[0]["ask"], {"questions": QUESTIONS})

    def test_answer_in_terminal_falls_through(self):
        self.bash("kanvas start T-01")
        self.reply_later({"at": "2026-12-17T12:00:00Z", "by": "human", "text": "In the terminal",
                          "answer": "terminal"})
        out = self.ask()
        self.assertEqual((out.returncode, out.stdout), (0, ""), out.stderr)

    def test_notes_without_answer_keep_waiting(self):
        self.bash("kanvas start T-01")
        self.reply_later({"at": "2026-12-17T12:00:00Z", "by": "codex", "text": "Unrelated"})
        self.env["KANVAS_HOOK_TIMEOUT"] = "0.5"
        out = self.ask()
        self.assertEqual((out.returncode, out.stdout), (0, ""), out.stderr)

    def test_no_task_falls_through_without_touching_board(self):
        out = self.ask()
        self.assertEqual((out.returncode, out.stdout), (0, ""), out.stderr)
        self.assertEqual(self.notes(), [])

    def test_finish_and_pause_clear_the_task(self):
        for end in ("kanvas finish T-01 -m done", "kanvas pause T-01"):
            self.bash("kanvas start T-01")
            self.bash(end)
            out = self.ask()
            self.assertEqual((out.returncode, out.stdout), (0, ""), out.stderr)
        self.assertEqual(self.notes(), [])

    def test_sessions_are_kept_apart(self):
        self.bash("kanvas start T-01")
        out = self.run_hook({"session_id": "other", "hook_event_name": "PreToolUse",
                             "tool_name": "AskUserQuestion", "tool_input": {"questions": QUESTIONS}})
        self.assertEqual((out.returncode, out.stdout), (0, ""), out.stderr)
        self.assertEqual(self.notes(), [])

    def test_failed_ask_falls_through(self):
        self.bash("kanvas start T-01")
        kanvas.mutate(self.board, lambda b: b["tasks"][0].update(state="review"))
        out = self.ask()
        self.assertEqual((out.returncode, out.stdout), (0, ""), out.stderr)

    def test_unrelated_input_is_ignored(self):
        for event in ({"hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}},
                      {"hook_event_name": "Stop"}):
            out = self.run_hook(event)
            self.assertEqual((out.returncode, out.stdout), (0, ""), out.stderr)
        out = subprocess.run([sys.executable, self.hook], input="not json", capture_output=True, text=True, env=self.env)
        self.assertEqual((out.returncode, out.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()
