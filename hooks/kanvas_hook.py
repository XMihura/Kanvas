#!/usr/bin/env python3
"""Claude Code hook: puts an agent's AskUserQuestion on its Kanvas card and returns the board's answer.

- PostToolUse(Bash): `kanvas start ID` records which task this session holds; `finish` or `pause` clears it.
- PreToolUse(AskUserQuestion): when the session holds a task, asks on the card with `kanvas ask ID --json`,
  waits for a note carrying `answer`, and answers the tool with it. With no task, an answer of "terminal",
  a failed ask or a timeout, it prints nothing, so the normal dialog shows.

Standard library only, and self-contained, so it runs from a fixed copy such as ~/.claude/hooks/kanvas_hook.py.
It needs a `kanvas` with `ask --json` (Kanvas fork, KV-01). Environment: KANVAS_HOOK_CLI (the kanvas command,
default `kanvas`), KANVAS_HOOK_STATE (state folder), KANVAS_HOOK_TIMEOUT (seconds, default
1800), KANVAS_HOOK_POLL (seconds between board reads, default 1).
"""

import json
import os
import re
import shlex
import subprocess
import sys
import time

COMMAND = re.compile(r"\bkanvas(?:\.py)?\s+(start|finish|pause)\s+([A-Za-z]+-\d+)")


def find_board(start):
    """The nearest kanvas.json in `start` or a parent folder, as `kanvas` finds it."""
    d = os.path.abspath(start or os.getcwd())
    while not os.path.isfile(os.path.join(d, "kanvas.json")):
        if os.path.dirname(d) == d:
            return None
        d = os.path.dirname(d)
    return os.path.join(d, "kanvas.json")


def state_file(session_id):
    folder = os.environ.get("KANVAS_HOOK_STATE") or os.path.expanduser("~/.local/state/kanvas-hook")
    return os.path.join(folder, re.sub(r"[^\w-]", "_", session_id) + ".json")


def on_bash(event):
    path = state_file(event["session_id"])
    for verb, task in COMMAND.findall(event.get("tool_input", {}).get("command", "")):
        if verb == "start":
            # shortcut: the board is the one nearest the session's folder; `kanvas -b PATH start` is not followed.
            board = find_board(event.get("cwd"))
            if board:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    json.dump({"task": task.upper(), "board": board}, f)
        elif os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                if json.load(f).get("task") == task.upper():
                    os.remove(path)


def task_notes(board, task):
    with open(board, encoding="utf-8-sig") as f:
        return next(t for t in json.load(f)["tasks"] if t["id"].upper() == task).get("notes", [])


def board_answer(answer):
    """The tool's `answers`: one string per question, multi-select labels joined as the dialog does."""
    return {q: ", ".join(a) if isinstance(a, list) else a for q, a in answer.items()}


def on_ask(event):
    try:
        with open(state_file(event["session_id"]), encoding="utf-8") as f:
            held = json.load(f)
    except (OSError, ValueError):
        return
    questions = event.get("tool_input", {}).get("questions")
    asked = subprocess.run(shlex.split(os.environ.get("KANVAS_HOOK_CLI", "kanvas")) + ["ask", held["task"], "-b", held["board"], "--json", "--stdin",
                            "--as", os.environ.get("KANVAS_AGENT", "claude-code")],
                           input=json.dumps(questions), capture_output=True, text=True)
    if asked.returncode != 0:
        return
    notes = task_notes(held["board"], held["task"])
    seen = max(i for i, n in enumerate(notes) if "ask" in n) + 1
    deadline = time.time() + float(os.environ.get("KANVAS_HOOK_TIMEOUT", 1800))
    while time.time() < deadline:
        for note in task_notes(held["board"], held["task"])[seen:]:
            answer = note.get("answer")
            if isinstance(answer, dict):
                print(json.dumps({"hookSpecificOutput": {
                    "hookEventName": "PreToolUse", "permissionDecision": "allow",
                    "updatedInput": dict(event["tool_input"], answers=board_answer(answer))}}))
                return
            if answer == "terminal":
                return
        time.sleep(float(os.environ.get("KANVAS_HOOK_POLL", 1)))


def main():
    try:
        event = json.load(sys.stdin)
        if event.get("tool_name") == "Bash" and event.get("hook_event_name") == "PostToolUse":
            on_bash(event)
        elif event.get("tool_name") == "AskUserQuestion" and event.get("hook_event_name") == "PreToolUse":
            on_ask(event)
    except Exception as e:  # a broken hook must never block the agent: the normal flow goes on
        print(f"kanvas hook: {e}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
