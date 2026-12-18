# /// script
# requires-python = ">=3.10"
# dependencies = ["claude-agent-sdk"]
# ///
"""KV-10 spike: one long-lived Claude Agent SDK session that oversees a Kanvas board.

Run:  uv run overseer/overseer.py [--board PATH] [--port 8788]
Then open http://127.0.0.1:8788/ for the chat. Set OVERSEER_HUMAN_DM to the Slack channel id of your DM with
the overseer: the one place it may post without asking; every other Slack send waits in Needs you. Board changes wake the session; tool calls that are the
human's (see gates.py) are refused and land in Needs you instead.

A sidecar, not part of kanvas.py: kanvas.py stays standard-library only, and the SDK needs Python 3.10+.
shortcut: SSE fan-out and Needs you live in memory; persist them before the build.
"""

import argparse
import asyncio
import json
import os
import queue
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, HookMatcher,
                              PermissionResultDeny, ResultMessage, SystemMessage, TextBlock, ToolUseBlock)

import gates

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.join(os.path.dirname(HERE), "skill", "manager", "SKILL.md")
POLL = 2  # seconds between board checks
ME = "overseer"  # signs its kanvas notes, so its own writes do not wake it

subscribers = []  # one queue.Queue per open /stream
needs_you = []    # {"at", "tool", "input", "why"}
spend = {"day": time.strftime("%Y-%m-%d"), "usd": 0.0, "turns": 0}


def publish(kind, **data):
    line = json.dumps({"kind": kind, "at": time.strftime("%H:%M:%S"), **data})
    print(line, flush=True)
    for q in list(subscribers):
        q.put(line)


async def gate_hook(input_data, tool_use_id, context):
    """PreToolUse: runs for every tool call, whatever the permission mode, so nothing skips the Needs-you gates."""
    why = gates.needs_you(input_data["tool_name"], input_data.get("tool_input") or {}, os.environ.get("OVERSEER_HUMAN_DM"))
    if not why:
        return {}
    item = {"at": time.strftime("%H:%M:%S"), "tool": input_data["tool_name"],
            "input": input_data.get("tool_input"), "why": why}
    needs_you.append(item)
    publish("needs_you", **item)
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": f"This is the human's call ({why}). It is now in their Needs-you queue; carry on with other work."}}


async def ask_tom(tool, inp, context):
    """A permission rule said "ask" and no one sits at a terminal: the ask goes to Needs you instead of hanging.
    shortcut: denies at once; the build should hold the call until the human answers in the board."""
    item = {"at": time.strftime("%H:%M:%S"), "tool": tool, "input": inp, "why": "permission ask: " + (context.title or tool)}
    needs_you.append(item)
    publish("needs_you", **item)
    return PermissionResultDeny(message="The human must approve this; it is in their Needs-you queue. Carry on with other work.")


def options(board_dir, budget, ask_rule=None, resume=None):
    with open(SKILL, encoding="utf-8") as f:
        skill = f.read()
    return ClaudeAgentOptions(
        cwd=board_dir,
        # The user's own settings: the same permission rules, auto mode, hooks, MCP servers and memory as a terminal.
        setting_sources=["user", "project", "local"],
        # A lean toolset (gates.TOOLS, Slack and Jira the only MCP servers) keeps the cold start cheap; gates guard Bash.
        tools=gates.TOOLS,
        skills=["kanvas"],
        system_prompt={"type": "preset", "preset": "claude_code",
                       "append": "You are the Kanvas factory overseer, running unattended inside `kanvas serve`. "
                                 "Messages starting 'Board events:' come from the board, not from the human. "
                                 "Pass -m to every kanvas state change and never pass --as: KANVAS_AGENT signs you "
                                 "as overseer, so your own moves don't wake you. "
                                 "Follow the kanvas-manager skill below.\n\n" + skill},
        hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[gate_hook])]},
        can_use_tool=ask_tom,
        settings=gates.settings(ask_rule),
        env={"KANVAS_AGENT": ME},
        max_budget_usd=budget,
        resume=resume,
    )


async def run_session(board_path, inbox, budget, ask_rule=None, resume=None):
    async with ClaudeSDKClient(options=options(os.path.dirname(board_path), budget, ask_rule, resume)) as client:
        while True:
            text = await inbox.get()
            publish("input", text=text)
            try:
                await turn(client, text)
            except Exception as e:  # one failed turn must not end the overseer
                publish("error", text=f"{type(e).__name__}: {e}")


async def turn(client, text):
    await client.query(text)
    async for msg in client.receive_response():
        if isinstance(msg, SystemMessage) and msg.subtype == "init":
            d = msg.data
            publish("init", session=d.get("session_id"), model=d.get("model"),
                    permission_mode=d.get("permissionMode"), api_key_source=d.get("apiKeySource"),
                    tools=len(d.get("tools") or []), mcp=[s.get("name") for s in d.get("mcp_servers") or []])
        elif isinstance(msg, AssistantMessage):
            for b in msg.content:
                if isinstance(b, TextBlock):
                    publish("text", text=b.text)
                elif isinstance(b, ToolUseBlock):
                    publish("tool", name=b.name, input=b.input)
        elif isinstance(msg, ResultMessage):
            today = time.strftime("%Y-%m-%d")
            if spend["day"] != today:
                spend.update(day=today, usd=0.0, turns=0)
            # total_cost_usd is the session's running total, not this turn's.
            cost = 0.0
            if msg.total_cost_usd is not None:
                cost = msg.total_cost_usd - spend.get("session_total", 0)
                spend["session_total"] = msg.total_cost_usd
            spend["usd"] += cost
            spend["turns"] += 1
            if msg.is_error or msg.subtype != "success":
                publish("error", text=f"turn ended with {msg.subtype}")
            publish("result", turn_usd=round(cost, 4), session_usd=msg.total_cost_usd, duration_ms=msg.duration_ms,
                    usage=msg.usage, spend_today=round(spend["usd"], 4))


async def watch_board(board_path, inbox):
    """Wakes the session when the board changes. The board file is the one event source kanvas.py already has."""
    def load():
        with open(board_path, encoding="utf-8") as f:
            return json.load(f)
    old, mtime = load(), os.stat(board_path).st_mtime_ns
    while True:
        await asyncio.sleep(POLL)
        try:
            m = os.stat(board_path).st_mtime_ns
            if m == mtime:
                continue
            new = load()
        except (OSError, ValueError):
            continue  # moved away or caught mid-write; the next tick reads it
        mtime, events = m, gates.board_events(old, new, me=ME)
        old = new
        if events:
            await inbox.put("Board events:\n" + "\n".join(f"- {e}" for e in events))


PAGE = b"""<!doctype html><meta charset=utf-8><title>Overseer</title>
<style>body{font:14px system-ui;margin:1rem;max-width:50rem}#log div{margin:.3rem 0;white-space:pre-wrap}
.needs_you{background:#fee;padding:.3rem}.tool{color:#666}.result{color:#090}</style>
<h1>Overseer</h1><div id=log></div><form id=f><input id=t size=60 autofocus><button>Send</button></form>
<script>
const log=document.getElementById('log');
new EventSource('stream').onmessage=e=>{const m=JSON.parse(e.data),d=document.createElement('div');d.className=m.kind;
d.textContent=m.at+' '+m.kind+': '+(m.text||m.why&&(m.why+' - '+m.tool)||m.name&&(m.name+' '+JSON.stringify(m.input))||JSON.stringify(m));log.append(d)};
f.onsubmit=e=>{e.preventDefault();fetch('chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({text:t.value})});t.value=''};
</script>"""


def http_handler(loop, inbox, port):
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _json(self, obj, code=200):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _host_ok(self):
            # Rejecting foreign Host headers blocks DNS-rebinding pages, as kanvas.py does.
            if (self.headers.get("Host") or "") in hosts:
                return True
            self._json({"error": "Host not allowed"}, 403)
            return False

        def do_GET(self):
            if not self._host_ok():
                return
            if self.path == "/":
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(PAGE)))
                self.end_headers()
                return self.wfile.write(PAGE)
            if self.path == "/needs-you":
                return self._json({"items": needs_you, "spend": spend})
            if self.path == "/stream":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                q = queue.Queue()
                subscribers.append(q)
                try:
                    while True:
                        try:
                            line = q.get(timeout=15)
                            self.wfile.write(f"data: {line}\n\n".encode())
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    subscribers.remove(q)
                return
            self._json({"error": "Not found"}, 404)

        def do_POST(self):
            # JSON only, so another site's form cannot post here without a CORS preflight.
            if not self._host_ok():
                return
            if self.path != "/chat" or not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self._json({"error": "Expected JSON at /chat"}, 400)
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 <= length <= 64 * 1024:
                    raise ValueError("bad length")
                text = str(json.loads(self.rfile.read(length) or b"{}").get("text", "")).strip()
            except (ValueError, AttributeError):
                return self._json({"error": "Expected a JSON object with text, at most 64 KB"}, 400)
            if not text:
                return self._json({"error": "Empty message"}, 400)
            asyncio.run_coroutine_threadsafe(inbox.put(text), loop)
            self._json({"queued": True})
    return Handler


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--board", default=None, help="kanvas.json; default: found from the current folder as the CLI does")
    ap.add_argument("--port", type=int, default=8788)
    ap.add_argument("--budget", type=float, default=1.0, help="max_budget_usd for the session (spike safety cap)")
    ap.add_argument("--ask-rule", help="spike only: add this permissions.ask rule, e.g. 'Bash(date:*)'")
    ap.add_argument("--say", help="send this first message, then keep running")
    ap.add_argument("--resume", help="session id of the conversation to carry on (kanvas serve --overseer passes it)")
    args = ap.parse_args()
    # It runs on the human's Claude login: a stray key must not bill an account by surprise. The init event's
    # api_key_source shows which one it used.
    os.environ.pop("ANTHROPIC_API_KEY", None)
    board_path = args.board or gates.kanvas.find_board(os.getcwd())
    if not board_path or not os.path.isfile(board_path):
        sys.exit("No kanvas.json found here or above; pass --board PATH.")
    inbox = asyncio.Queue()
    loop = asyncio.get_running_loop()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), http_handler(loop, inbox, args.port))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Overseer for {board_path} at http://127.0.0.1:{args.port}/", file=sys.stderr, flush=True)
    if args.say:
        await inbox.put(args.say)
    await asyncio.gather(run_session(board_path, inbox, args.budget,
                                     args.ask_rule,
                                     args.resume), watch_board(board_path, inbox))


if __name__ == "__main__":
    asyncio.run(main())
