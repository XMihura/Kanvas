"""A local ACP peer for the server and browser tests. No network, credentials or model."""

import json
import os
import subprocess
import sys
import time


def receive(method=None):
    msg = json.loads(sys.stdin.buffer.readline())
    assert msg["jsonrpc"] == "2.0"
    if method:
        assert msg["method"] == method
    return msg


def send(**msg):
    print(json.dumps(dict(jsonrpc="2.0", **msg)), flush=True)


def cli(*args):
    subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "..", "kanvas.py"), *args],
                   check=True, stdout=subprocess.DEVNULL)


mode = sys.argv[1]
init = receive("initialize")
assert init["params"]["protocolVersion"] == 1 and not init["params"]["clientCapabilities"]
if mode == "bad":
    print("not JSON", flush=True)
    sys.exit()
send(id=init["id"], result={"protocolVersion": 2 if mode == "version" else 1, "agentCapabilities": {}})
new = receive("session/new")
assert os.path.samefile(new["params"]["cwd"], ".") and new["params"]["mcpServers"] == []
assert os.path.samefile(os.environ["KANVAS_BOARD"], "kanvas.json")
if mode == "auth":
    send(id=new["id"], error={"code": -32000, "message": "Sign in first"})
    sys.exit()
send(id=new["id"], result={"sessionId": "local"})
turn = receive("session/prompt")
assert turn["params"]["sessionId"] == "local"
assert sys.argv[2] in turn["params"]["prompt"][0]["text"]
if mode == "exit":
    sys.exit()
if mode == "stuck":
    send(method="session/update", params={"sessionId": "local", "update": {"sessionUpdate": "tool_call",
                                                                          "toolCallId": "t1", "title": "Running tests"}})
    time.sleep(20)
    sys.exit()
if mode == "end":
    send(id=turn["id"], result={"stopReason": "end_turn"})
    sys.exit()

send(id=50, method="fs/read_text_file", params={"sessionId": "local"})
assert receive()["error"]["code"] == -32601
for sid, kind, text in [("other", "agent_message_chunk", "wrong session"), ("local", "agent_thought_chunk", "private"),
                        ("local", "agent_message_chunk", "Hola "), ("local", "agent_message_chunk", "<img src=x>")]:
    send(method="session/update", params={"sessionId": sid, "update": {"sessionUpdate": kind,
                                                                      "content": {"type": "text", "text": text}}})
send(id="tool", method="session/request_permission", params={
    "sessionId": "local", "toolCall": {"toolCallId": "abc", "title": "Run tests", "kind": "execute",
                                       "rawInput": {"command": "python -m unittest"}},
    "options": [{"optionId": "all", "kind": "allow_always", "name": "Always allow"},
                {"optionId": "yes", "kind": "allow_once", "name": "Allow"},
                {"optionId": "no", "kind": "reject_once", "name": "Reject"}]})
if mode == "cancel":
    assert receive("session/cancel")["params"]["sessionId"] == "local"
    assert receive()["result"]["outcome"] == {"outcome": "cancelled"}
    send(id=turn["id"], result={"stopReason": "cancelled"})
    cli("note", sys.argv[2], "Cancellation acknowledged")
    sys.exit()
decision = receive()
assert decision["id"] == "tool"
assert decision["result"]["outcome"] == {"outcome": "selected", "optionId": "no" if mode == "reject" else "yes"}
if mode == "reject":
    send(id=turn["id"], result={"stopReason": "refusal"})
    sys.exit()

cli("start", sys.argv[2])
cli("ask", sys.argv[2], "Which color?")
send(id=turn["id"], result={"stopReason": "end_turn"})
reply = receive("session/prompt")
assert reply["params"] == {"sessionId": "local", "prompt": [{"type": "text", "text": "Azul eléctrico"}]}
cli("note", sys.argv[2], "Azul eléctrico")
cli("finish", sys.argv[2], "-m", "Updated the colors")
send(id=reply["id"], result={"stopReason": "end_turn"})
