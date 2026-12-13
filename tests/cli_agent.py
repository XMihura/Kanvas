"""A deterministic third-party worker for the browser test. Uses only Kanvas commands, no Python API."""

import json
import os
import subprocess
import sys


def run(*args):
    return subprocess.check_output([sys.executable, sys.argv[1], *args], timeout=40, encoding="utf-8")


def receive(kind):
    event = json.loads(run("wait", *session, "--timeout", "30"))
    assert event["type"] == "notice" and event["kind"] == kind, event
    assert event["session"] == connection["session"] and event["board"] == connection["board"]
    assert event["requests_work"] == (kind == "work")
    confirmation = json.loads(run("ack", *session, event["delivery_id"]))
    assert confirmation["first"]
    return event


if __name__ == "__main__":
    project = sys.argv[2]
    connection = json.loads(run("connect", "--as", "worker", "--label", project))
    assert os.path.samefile(connection["board"], "../kanvas.json")
    session = ["--session", connection["session"]]
    try:
        task = receive("work")["task"]
        run("start", *session, task)
        run("note", *session, task, "Working in " + project)
        if project == "Alpha":
            run("ask", *session, task, "Which theme?")
            answer = receive("answer")
            assert (answer["task"], answer["text"]) == (task, "Dark")
        run("finish", *session, task, "-m", "Finished in " + project)
    finally:
        run("disconnect", *session)
