"""The overseer's pure parts, standard library only: the Needs-you gate and the board events that wake it."""

import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import kanvas  # noqa: E402

# Bash commands that stay the human's, whatever the permission rules allow.
GATED_COMMANDS = [
    (re.compile(r"\bgh\s+pr\s+merge\b"), "merging a PR"),
    (re.compile(r"\bgit\s+push\b.*(--force|-f\b)"), "a force push"),
    (re.compile(r"(\bsed\s+-i|\btee\b|\bmv\b|\bcp\b|>).*\bkanvas\.json\b"), "editing the board file by hand"),
]


def needs_you(tool, inp):
    """Why this tool call waits for the human in Needs you, or None when the overseer may make it."""
    if tool.startswith("mcp__") and ("slack_send_message" in tool or "slack_schedule_message" in tool):
        # Channel ids start with C or G; a DM to the human starts with D and goes ahead.
        if not str(inp.get("channel_id", "")).startswith("D"):
            return "posting in a channel, such as a PR for colleague review"
    if tool.startswith("mcp__riskhub_prod_"):
        return "reading or changing prod data"
    if tool in ("Write", "Edit") and os.path.basename(str(inp.get("file_path", ""))) == kanvas.BOARD_FILE:
        return "editing the board file by hand"
    if tool == "Bash":
        cmd = str(inp.get("command", ""))
        for pattern, why in GATED_COMMANDS:
            if pattern.search(cmd):
                return why
    return None


def board_events(old, new, me=None):
    """What changed between two loads of the board, one line per change, for the overseer to react to.
    A task whose latest note is signed `me` changed by the overseer's own hand, so it does not wake it."""
    before = {t["id"]: t for t in old.get("tasks", [])}
    after = {t["id"]: t for t in new.get("tasks", [])}
    events = []
    for id, t in after.items():
        was = before.get(id)
        notes = t.get("notes") or []
        if me and notes and notes[-1].get("by") == me:
            continue
        if was is None:
            events.append(f"{id} added as {t['state']}")
            continue
        if was["state"] != t["state"]:
            events.append(f"{id} moved {was['state']} -> {t['state']}")
        q = kanvas.open_question(t)
        if q and q != kanvas.open_question(was):
            events.append(f"{id} asks: {kanvas.question_text(q)}")
    events += [f"{id} removed" for id in before if id not in after]
    return events
