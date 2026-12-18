"""The overseer's pure parts, standard library only: the Needs-you gate and the board events that wake it."""

import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import kanvas  # noqa: E402

# The overseer's whole toolset: it reads, and runs kanvas, gh and rex through Bash. No file-edit tools, but Bash can
# still write: GATED_COMMANDS below is what guards it.
# ToolSearch keeps MCP schemas deferred; without it every schema loads on the first turn.
TOOLS = ["Bash", "Read", "Grep", "Glob", "Skill", "ToolSearch"]
# Slack and Jira (claude.ai connectors, matched by URL); every other MCP server stays out.
MCP_SERVER_URLS = ["https://*.slack.com/*", "https://*.atlassian.com/*"]


def settings(ask_rule=None):
    """The --settings JSON for the overseer's session: its MCP allowlist, plus a spike-only permissions.ask rule."""
    s = {"allowedMcpServers": [{"serverUrl": u} for u in MCP_SERVER_URLS]}
    if ask_rule:
        s["permissions"] = {"ask": [ask_rule]}
    return json.dumps(s)


# Bash commands that stay the human's, whatever the permission rules allow.
# shortcut: regexes are a best-effort guard against the overseer's own mistakes, not a sandbox, and the only guard on
# Bash; the toolset above bounds the other tools and MCP. Tokenise with shlex if they start to over-gate.
BOARD = r"\S*kanvas\.json(?![\w.])"
GATED_COMMANDS = [
    (re.compile(r"\bgh\b.*\bpr\s+merge\b|/pulls/\d+/merge\b|\bmergePullRequest\b"), "merging a PR"),
    (re.compile(r"\bgit\b.*\bpush\b.*(\s--force|\s-[a-zA-Z]*f[a-zA-Z]*(\s|$)|[\s:]\+\S)"), "a force push"),
    (re.compile(rf">\s*{BOARD}|\bsed\s+-i.*{BOARD}|\b(tee|mv)\b[^|;&]*{BOARD}|\bcp\s+(-\S+\s+)*\S+\s+{BOARD}"
                rf"|\b(rm|truncate)\b[^|;&]*{BOARD}|\bgit\s+(checkout|restore)\b[^|;&]*{BOARD}"
                rf"|\b(python3?|perl|ruby|node)\b.*{BOARD}"), "editing the board file by hand"),
]
SLACK_SENDS = ("slack_send_message", "slack_schedule_message")


def needs_you(tool, inp, human_dm=None):
    """Why this tool call waits for the human in Needs you, or None when the overseer may make it.
    `human_dm` is the Slack channel id of the overseer's DM with the human, the one place it may post freely."""
    if tool.startswith("mcp__") and tool.endswith(SLACK_SENDS):
        if not human_dm or inp.get("channel_id") != human_dm:
            return "posting in Slack beyond your DM, such as a PR for colleague review"
    if tool.startswith("mcp__riskhub_prod_"):
        return "reading or changing prod data"
    if tool in ("Write", "Edit", "MultiEdit") and os.path.basename(str(inp.get("file_path", ""))) == kanvas.BOARD_FILE:
        return "editing the board file by hand"
    if tool == "Bash":
        cmd = str(inp.get("command", ""))
        for pattern, why in GATED_COMMANDS:
            if pattern.search(cmd):
                return why
    return None


def board_events(old, new, me=None):
    """What changed between two loads of the board, one line per change, for the overseer to react to.
    A task that gained a note signed `me`, or that `me` added, changed by the overseer's own hand, so it does not wake it. The overseer
    passes -m to every state change, so its own moves always carry a note."""
    before = {t["id"]: t for t in old.get("tasks", [])}
    after = {t["id"]: t for t in new.get("tasks", [])}
    events = []
    for id, t in after.items():
        was = before.get(id)
        notes = t.get("notes") or []
        if me and was and len(notes) > len(was.get("notes") or []) and notes[-1].get("by") == me:
            continue
        if was is None:
            if not (me and t.get("by") == me):
                events.append(f"{id} added as {t['state']}")
            continue
        if was["state"] != t["state"]:
            events.append(f"{id} moved {was['state']} -> {t['state']}")
        q = kanvas.open_question(t)
        if q and q != kanvas.open_question(was):
            events.append(f"{id} asks: {kanvas.question_text(q)}")
    events += [f"{id} removed" for id in before if id not in after]
    return events
