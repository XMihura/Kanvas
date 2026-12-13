"""Optional push adapters. The board and the CLI/JSON protocol work without this module."""

import base64
import json
import os
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import urlparse

if __package__:
    import kanvas_board as core
else:
    import kanvas as core


# MCP protocol versions the channel speaks. Claude Code's channel listener is documented not to register when a
# later revision is negotiated, so an unknown request gets the newest of these.
MCP_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")

CHANNEL_INSTRUCTIONS = (
    'Kanvas tells you what the human does in the task board, as <channel source="kanvas" delivery_id="..." task="..." kind="...">. '
    "Each event is a click of theirs (approve, start, YOLO, accept, send back, ask for changes, a note or an answer), "
    "the same as if they typed it in this chat, and its text says what it asks of you and what has to come first. "
    "As soon as you read one, call the kanvas_ack tool with its delivery_id, before anything else, so the board shows it arrived. "
    "Then act on it as the Kanvas skill says, starting tasks with `kanvas start ID`. "
    "The CLI still decides whether the task can start; if it refuses, tell the human why instead of working around it. "
    "Never approve, accept or mark tasks done yourself. "
    "Several requests that arrive together are separate tasks: acknowledge each, then take them one at a time."
)


class Channel(core.AgentSession):
    """`kanvas channel`: a Claude Code channel (an MCP server on stdin/stdout) for one board and one session."""

    def __init__(self, board_path, label, tool="claude-code", stdin=None, stdout=None, poll=0.5, agent=None):
        super().__init__(board_path, label, tool, agent)
        self.stdin = stdin or sys.stdin
        self.stdout = stdout or sys.stdout
        self.poll = poll
        self.out_lock = threading.Lock()
        self.deliver_lock = threading.Lock()
        self.ready = threading.Event()
        self.done = threading.Event()

    def send(self, msg):
        line = json.dumps(msg, ensure_ascii=False)
        with self.out_lock:
            self.stdout.write(line + "\n")
            self.stdout.flush()

    # Bridges to agents that take one message per turn (Codex, OpenCode) wait until the agent is free and hand over
    # every notice due as one message, written then: one turn instead of one per notice, and nothing stale in it.
    batch = False
    # A bridge that can put a message into the agent's current turn (OpenCode) hands over the human's words for a
    # task (core.URGENT_KINDS) at once, even while the agent works; the rest still waits.
    steer = False

    def idle(self):
        """Whether the agent can take a message now."""
        return True

    def deliver_pending(self):
        with self.deliver_lock:
            self.claim_waiting()
            mine = [d for d in core.deliveries(self.board) if d.get("session") == self.id and self.due(d)]
            if not mine:
                return
            busy = self.batch and not self.idle()
            if busy:
                mine = [d for d in mine if self.steer and d.get("kind") in core.URGENT_KINDS]
                if not mine:
                    return
            valid, board = [], None
            for d in reversed(mine):  # oldest first
                why, board = self.check(d)
                if why:
                    self._set(d, "dropped", why)
                else:
                    valid.append(d)
            if not valid:
                return
            if self.batch:
                if self.push_batch(valid, board, self.known(), steer=busy):
                    for d in valid:
                        self._set(d, "delivered")
                return
            for d in valid:
                if self.push(d, board, self.known()):
                    self._set(d, "delivered")

    def push_batch(self, ds, board, known, steer=False):
        return all(self.push(d, board, known) for d in ds)

    def push(self, d, board, known):
        """Put the notice into the session; False leaves it pending for the next round."""
        self.send({"jsonrpc": "2.0", "method": "notifications/claude/channel", "params": {
            "content": core.event_message(d, board, known),
            "meta": {"delivery_id": d["id"], "task": d["task"], "kind": d.get("kind", "work"),
                     "board": core.board_name(self.board)}}})
        return True

    def ack(self, did):
        with self.deliver_lock:
            return core.ack_delivery(self.board, did, self.id)

    def fail_pending(self, why):
        with self.deliver_lock:
            for d in core.deliveries(self.board):
                if d.get("session") == self.id and d.get("status") == "pending":
                    self._set(d, "failed", why)

    def loop(self):
        last = 0.0
        while not self.done.wait(self.poll):
            try:
                if time.time() - last >= core.SESSION_BEAT:
                    self.beat()
                    last = time.time()
                if self.ready.is_set():
                    self.deliver_pending()
            except (core.KanvasError, OSError) as e:
                print(f"kanvas channel: {e}", file=sys.stderr, flush=True)

    def tools(self):
        return [{
            "name": "kanvas_ack",
            "description": "Confirm to the Kanvas board that you received a request it sent to this session. "
                           "Call it with the delivery_id of each <channel source=\"kanvas\"> event as soon as you read it.",
            "inputSchema": {"type": "object", "properties": {"delivery_id": {"type": "string"}},
                            "required": ["delivery_id"]},
        }]

    def answer(self, msg):
        """The reply to one JSON-RPC message, or None for notifications."""
        method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if mid is None:
            if method == "notifications/initialized":
                self.ready.set()
            return None
        if method == "initialize":
            asked = params.get("protocolVersion")
            version = asked if asked in MCP_VERSIONS else MCP_VERSIONS[-1]
            result = {"protocolVersion": version,
                      "capabilities": {"experimental": {"claude/channel": {}}, "tools": {}},
                      "serverInfo": {"name": "kanvas", "version": core.VERSION},
                      "instructions": CHANNEL_INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": self.tools()}
        elif method == "tools/call":
            if params.get("name") != "kanvas_ack":
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"Unknown tool {params.get('name')}"}}
            try:
                text, bad = self.ack((params.get("arguments") or {}).get("delivery_id")), False
            except (core.KanvasError, OSError) as e:
                text, bad = str(e), True
            result = {"content": [{"type": "text", "text": text}], "isError": bad}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def run(self):
        core.prune_agents(self.board)
        self.beat()
        worker = threading.Thread(target=self.loop, daemon=True)
        worker.start()
        try:
            for line in self.stdin:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except ValueError:
                    self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                    continue
                for m in msg if isinstance(msg, list) else [msg]:
                    reply = self.answer(m) if isinstance(m, dict) else None
                    if reply:
                        self.send(reply)
        finally:
            self.done.set()
            worker.join(timeout=2)
            self.fail_pending("the agent session closed before the request reached it")
            try:
                os.remove(self.session_path())
            except OSError:
                pass


def cmd_channel(args):
    path = core.board_path(args)
    folder = os.path.basename(os.path.dirname(path))
    label = args.label or os.environ.get("KANVAS_AGENT") or f"Claude Code · {folder}"
    if sys.stdin.isatty():
        print("kanvas channel talks to Claude Code over stdin/stdout. Add it to the project's .mcp.json and start\n"
              "Claude Code with: claude --dangerously-load-development-channels server:kanvas", file=sys.stderr)
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    # Text on stdout would break the protocol: everything else goes to stderr.
    Channel(path, label, agent=getattr(args, "as_name", None)).run()


class WebSocket:
    """A small WebSocket client for a local server: text frames of JSON, as the Codex app server speaks."""

    def __init__(self, url, timeout=10):
        parts = urlparse(url)
        if parts.scheme != "ws" or not parts.hostname:
            raise core.KanvasError(f"Expected a ws://host:port address, not {url}")
        self.sock = socket.create_connection((parts.hostname, parts.port or 80), timeout=timeout)
        self.buf = b""
        self.lock = threading.Lock()
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        self.sock.sendall((f"GET {parts.path or '/'} HTTP/1.1\r\nHost: {parts.netloc}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode("ascii"))
        while b"\r\n\r\n" not in self.buf:
            self._recv()
        head, _, self.buf = self.buf.partition(b"\r\n\r\n")
        status = head.split(b"\r\n")[0].decode("latin-1")
        if status.split(" ")[1:2] != ["101"]:
            raise core.KanvasError(f"{url} did not accept a WebSocket: {status}")
        self.sock.settimeout(None)

    def _recv(self):
        chunk = self.sock.recv(65536)
        if not chunk:
            raise EOFError("the server closed the connection")
        self.buf += chunk

    def _take(self, n):
        while len(self.buf) < n:
            self._recv()
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _frame(self, op, payload):
        n, key = len(payload), os.urandom(4)
        size = bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + n.to_bytes(2, "big") if n < 65536 \
            else bytes([0x80 | 127]) + n.to_bytes(8, "big")
        with self.lock:
            self.sock.sendall(bytes([0x80 | op]) + size + key + bytes(b ^ key[i % 4] for i, b in enumerate(payload)))

    def send(self, obj):
        self._frame(1, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def recv(self):
        """The next JSON message; answers pings, and raises EOFError when the server closes."""
        data = b""
        while True:
            b0, b1 = self._take(2)
            n = b1 & 0x7F
            if n == 126:
                n = int.from_bytes(self._take(2), "big")
            elif n == 127:
                n = int.from_bytes(self._take(8), "big")
            mask = self._take(4) if b1 & 0x80 else None
            payload = self._take(n)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            op = b0 & 0x0F
            if op == 8:
                raise EOFError("the server closed the connection")
            if op == 9:
                self._frame(10, payload)
                continue
            if op == 10:
                continue
            data += payload
            if b0 & 0x80:
                return json.loads(data.decode("utf-8"))

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class CodexBridge(Channel):
    """`kanvas codex`: tells a Codex conversation about the board, through the Codex app server that the Codex
    interface also uses (`codex app-server --listen ws://...` and `codex --remote ws://...`). Notices wait while Codex
    works; once it is idle, all of them start one new turn, written from the board as it is then."""

    batch = True

    def __init__(self, board_path, label, url, thread=None, poll=0.5, agent=None):
        super().__init__(board_path, label, tool="codex", poll=poll, agent=agent)
        self.url, self.thread = url, thread
        self.ws = None
        self.calls, self.answers, self.next_id = {}, {}, 1
        self.calls_lock = threading.Lock()
        self.turn = None        # the turn Codex is working on, when known
        self.busy = False       # Codex is working, on a turn this bridge may not know yet
        self.closed = threading.Event()

    def request(self, method, params=None, timeout=30):
        with self.calls_lock:
            mid, self.next_id = self.next_id, self.next_id + 1
            done = self.calls[mid] = threading.Event()
        self.ws.send({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}})
        if not done.wait(timeout) or self.closed.is_set() and mid not in self.answers:
            raise core.KanvasError(f"Codex did not answer {method}")
        msg = self.answers.pop(mid)
        if "error" in msg:
            raise core.KanvasError(f"Codex refused {method}: {msg['error'].get('message', msg['error'])}")
        return msg.get("result") or {}

    def reader(self):
        try:
            while True:
                msg = self.ws.recv()
                if "id" in msg and ("result" in msg or "error" in msg):
                    with self.calls_lock:
                        done = self.calls.pop(msg["id"], None)
                    if done:
                        self.answers[msg["id"]] = msg
                        done.set()
                    continue
                if "id" in msg and "method" in msg:
                    # Approvals and other questions are for the person at the Codex interface, not the board.
                    continue
                p = msg.get("params") or {}
                if p.get("threadId") != self.thread:
                    continue
                if msg.get("method") == "turn/started":
                    self.turn, self.busy = (p.get("turn") or {}).get("id"), True
                elif msg.get("method") == "turn/completed":
                    self.turn, self.busy = None, False
                elif msg.get("method") == "thread/status/changed":
                    self.busy = (p.get("status") or {}).get("type") == "active"
                    if not self.busy:
                        self.turn = None
        except (EOFError, OSError, ValueError) as e:
            print(f"kanvas codex: lost the Codex app server: {e}", file=sys.stderr, flush=True)
        finally:
            self.closed.set()
            with self.calls_lock:
                for done in self.calls.values():
                    done.set()

    def find_thread(self):
        """The Codex conversation open in this board's project. Several make the choice the human's (--thread)."""
        if self.thread:
            return self.thread
        folder = os.path.normcase(os.path.realpath(os.path.dirname(self.board)))
        here = []
        for tid in self.request("thread/loaded/list").get("data") or []:
            thread = self.request("thread/read", {"threadId": tid}).get("thread") or {}
            cwd = thread.get("cwd") or next((e.get("cwd") for e in thread.get("environments") or [] if e.get("cwd")), None)
            if cwd and (os.path.normcase(os.path.realpath(cwd)) + os.sep).startswith(folder + os.sep):
                here.append(tid)
        if len(here) > 1:
            raise core.KanvasError(f"Several Codex conversations are open in this project: {', '.join(here)}. Pick one with --thread ID")
        return here[0] if here else None

    def idle(self):
        return not self.busy and not self.turn

    def push_batch(self, ds, board, known, steer=False):
        ids = [d["id"] for d in ds]
        text = f"[Kanvas board notice {' '.join(ids)}]\n" + core.batch_message(ds, board, known, f"run `{core.ack_command(self.board, ids)}`")
        try:
            self.request("turn/start", {"threadId": self.thread, "input": [{"type": "text", "text": text}]})
        except core.KanvasError as e:
            print(f"kanvas codex: {e}", file=sys.stderr, flush=True)
            return False
        self.busy = True  # until Codex says the turn ended
        return True

    def run(self):
        self.ws = WebSocket(self.url)
        threading.Thread(target=self.reader, daemon=True).start()
        self.request("initialize", {"clientInfo": {"name": "kanvas", "title": "Kanvas", "version": core.VERSION}})
        self.ws.send({"jsonrpc": "2.0", "method": "initialized"})
        while not self.closed.is_set():
            self.thread = self.find_thread()
            if self.thread:
                break
            print("kanvas codex: waiting for a Codex conversation in this project "
                  "(start one with `codex --remote " + self.url + "`)", file=sys.stderr, flush=True)
            self.closed.wait(3)
        if self.closed.is_set():
            raise core.KanvasError(f"Lost the Codex app server at {self.url}")
        resumed = self.request("thread/resume", {"threadId": self.thread, "excludeTurns": True}).get("thread") or {}
        self.busy = (resumed.get("status") or {}).get("type") == "active"
        print(f"kanvas codex: telling Codex conversation {self.thread} about {core.board_name(self.board)}", file=sys.stderr, flush=True)
        core.prune_agents(self.board)
        self.beat()
        self.ready.set()
        worker = threading.Thread(target=self.loop, daemon=True)
        worker.start()
        try:
            self.closed.wait()
        except KeyboardInterrupt:
            pass
        finally:
            self.done.set()
            worker.join(timeout=2)
            self.fail_pending("the Codex conversation closed before the notice reached it")
            self.ws.close()
            try:
                os.remove(self.session_path())
            except OSError:
                pass


class OpenCodeBridge(Channel):
    """`kanvas opencode`: tells an OpenCode session about the board, through the OpenCode server that its interface
    uses (`opencode api`, which knows the server and its password). Each notice is queued in the session: OpenCode
    delivers it when the agent is free, so a notice never cuts into its work. Notices wait while the agent works; once
    it is free, all of them go as one message, written from the board as it is then."""

    batch = True
    steer = True

    def __init__(self, board_path, label, directory, session=None, poll=0.5, api=None, agent=None):
        super().__init__(board_path, label, tool="opencode", poll=poll, agent=agent)
        self.directory = os.path.normcase(os.path.realpath(directory))
        self.session = session
        self.api = api or self.opencode_api
        self.closed = threading.Event()

    @staticmethod
    def opencode_api(*args, data=None):
        cmd = ["opencode", "api", *args] + (["--data", json.dumps(data, ensure_ascii=False)] if data is not None else [])
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=30)
        except FileNotFoundError:
            raise core.KanvasError("OpenCode is not installed here: `opencode` is not on the PATH")
        except subprocess.TimeoutExpired:
            raise core.KanvasError("OpenCode's server did not answer in 30 s")
        out = proc.stdout.decode("utf-8", "replace")
        if proc.returncode != 0:
            raise core.KanvasError(f"OpenCode refused {' '.join(args)}: {(proc.stderr or proc.stdout).decode('utf-8', 'replace').strip()[:300]}")
        try:
            return json.loads(out) if out.strip() else {}
        except ValueError:
            raise core.KanvasError(f"OpenCode answered {' '.join(args)} with something that is not JSON")

    def find_session(self):
        """The OpenCode session working in this folder. Several make the choice the human's (--session)."""
        if self.session:
            return self.session
        here = []
        for s in (self.api("GET", "/api/session", "--param", "limit=200").get("data") or []):
            loc = (s.get("location") or {}).get("directory") or s.get("directory")
            if s.get("parentID") or not loc or (s.get("time") or {}).get("archived"):
                continue
            if os.path.normcase(os.path.realpath(loc)) == self.directory:
                here.append(s["id"])
        if len(here) > 1:
            raise core.KanvasError(f"Several OpenCode sessions work in {self.directory}: {', '.join(here)}. Pick one with --session ID")
        return here[0] if here else None

    def idle(self):
        """OpenCode lists the sessions running a turn; this one is free when it is not among them."""
        try:
            running = self.api("GET", "/api/session/active").get("data") or {}
        except core.KanvasError as e:
            print(f"kanvas opencode: {e}", file=sys.stderr, flush=True)
            return False
        return self.session not in running

    def push_batch(self, ds, board, known, steer=False):
        ids = [d["id"] for d in ds]
        text = f"[Kanvas board notice {' '.join(ids)}]\n" + core.batch_message(ds, board, known, f"run `{core.ack_command(self.board, ids)}`")
        try:
            # steer: into the turn running now, for the human's words; queue: when the agent is free.
            self.api("POST", f"/api/session/{self.session}/prompt",
                     data={"text": text, "delivery": "steer" if steer else "queue"})
        except core.KanvasError as e:
            print(f"kanvas opencode: {e}", file=sys.stderr, flush=True)
            return False
        return True

    def run(self):
        while not self.closed.is_set():
            self.session = self.find_session()
            if self.session:
                break
            print(f"kanvas opencode: waiting for an OpenCode session in {self.directory}", file=sys.stderr, flush=True)
            self.closed.wait(3)
        if not self.session:
            return
        print(f"kanvas opencode: telling OpenCode session {self.session} about {core.board_name(self.board)}", file=sys.stderr, flush=True)
        core.prune_agents(self.board)
        self.beat()
        self.ready.set()
        worker = threading.Thread(target=self.loop, daemon=True)
        worker.start()
        try:
            self.closed.wait()
        except KeyboardInterrupt:
            pass
        finally:
            self.done.set()
            worker.join(timeout=2)
            self.fail_pending("the OpenCode session closed before the notice reached it")
            try:
                os.remove(self.session_path())
            except OSError:
                pass


def cmd_opencode(args):
    path = core.board_path(args)
    directory = os.path.abspath(args.directory or os.getcwd())
    OpenCodeBridge(path, args.label or f"OpenCode · {os.path.basename(directory)}", directory, args.session,
                   agent=getattr(args, "as_name", None)).run()


def cmd_codex(args):
    path = core.board_path(args)
    folder = os.path.basename(os.path.dirname(path))
    CodexBridge(path, args.label or f"Codex · {folder}", args.server, args.thread, agent=getattr(args, "as_name", None)).run()


def add_commands(add):
    p = add("channel", cmd_channel, "connect an agent session to the board, so the human can send it tasks "
                                    "(a Claude Code channel: run by Claude Code from .mcp.json, not by hand)")
    p.add_argument("--label", help="the session's name in the board (default: $KANVAS_AGENT or 'Claude Code · <folder>')")
    p = add("opencode", cmd_opencode, "connect an OpenCode session to the board through the OpenCode server, so your "
                                      "clicks in the board reach it")
    p.add_argument("--session", metavar="ID", help="the session to tell (default: the one working in --directory)")
    p.add_argument("--directory", metavar="DIR", help="the folder the OpenCode session works in (default: this one)")
    p.add_argument("--label", help="the session's name in the board (default: 'OpenCode · <folder>')")
    p = add("codex", cmd_codex, "connect a Codex conversation to the board through the Codex app server, so your clicks "
                                "in the board reach it")
    p.add_argument("--server", required=True, metavar="URL",
                   help="the app server Codex runs on, as started with `codex app-server --listen ws://127.0.0.1:PORT`")
    p.add_argument("--thread", metavar="ID", help="the conversation to tell (default: the one open in this project)")
    p.add_argument("--label", help="the session's name in the board (default: 'Codex · <folder>')")
