"""Smoke tests of kanvas.html in headless Chrome against `kanvas.py serve`. Run with the suite:

    python -m unittest discover -s tests -v

They look for Chrome or Chromium on PATH and in the usual install folders, and skip without one. KANVAS_TEST_CHROME
names the browser to use (a command or a path); when it is set, a missing browser fails the tests instead.
"""

import base64
import io
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import kanvas  # noqa: E402

SCRIPT = os.path.join(ROOT, "kanvas.py")
CHROME_NAMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")


def chrome_paths():
    yield "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    yield "/Applications/Chromium.app/Contents/MacOS/Chromium"
    for var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if os.environ.get(var):
            yield os.path.join(os.environ[var], "Google", "Chrome", "Application", "chrome.exe")


def find_chrome(test):
    wanted = os.environ.get("KANVAS_TEST_CHROME")
    if wanted:
        found = shutil.which(wanted)
        if not found:
            test.fail(f"KANVAS_TEST_CHROME is {wanted!r}, which is not a program")
        return found
    found = next(filter(None, map(shutil.which, CHROME_NAMES)), None) or next(filter(os.path.isfile, chrome_paths()), None)
    if not found:
        test.skipTest(f"Chrome is not installed (looked for {', '.join(CHROME_NAMES)} and the usual install folders); "
                      "set KANVAS_TEST_CHROME to run the browser tests")
    return found


def read(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def stop(proc):
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def described(details):
    return details.get("exception", {}).get("description") or details["text"]


def masked(data, key):
    n = len(data)
    return (int.from_bytes(data, "big") ^ int.from_bytes((key * (n // 4 + 1))[:n], "big")).to_bytes(n, "big")


class DevTools:
    """A connection to Chrome's DevTools protocol. Python's standard library has no WebSocket client, and a local
    Chrome needs only a small part of one: masked text frames out, whole or fragmented frames in."""

    def __init__(self, url, timeout=10):
        parts = urllib.parse.urlsplit(url)
        self.sock = socket.create_connection((parts.hostname, parts.port), timeout=timeout)
        self.buf = bytearray()
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        self.sock.sendall(f"GET {parts.path} HTTP/1.1\r\nHost: {parts.netloc}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode("ascii"))
        while b"\r\n\r\n" not in self.buf:
            self._recv()
        head, _, rest = bytes(self.buf).partition(b"\r\n\r\n")
        if head.split(b" ")[1:2] != [b"101"]:
            raise ConnectionError(f"Chrome refused the DevTools connection: {head.decode('latin-1')}")
        self.buf = bytearray(rest)
        self.last = 0
        self.handlers = {}

    def close(self):
        self.sock.close()

    def _recv(self):
        chunk = self.sock.recv(65536)
        if not chunk:
            raise ConnectionError("Chrome closed the DevTools connection")
        self.buf += chunk

    def _take(self, n):
        while len(self.buf) < n:
            self._recv()
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def _frame(self, op, payload):
        n = len(payload)
        size = bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack(">H", n) if n < 65536 \
            else bytes([0x80 | 127]) + struct.pack(">Q", n)
        key = os.urandom(4)
        self.sock.sendall(bytes([0x80 | op]) + size + key + masked(payload, key))

    def _message(self):
        data = b""
        while True:
            b0, b1 = self._take(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._take(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._take(8))[0]
            key = self._take(4) if b1 & 0x80 else None
            payload = self._take(n)
            if key:
                payload = masked(payload, key)
            op = b0 & 0x0F
            if op == 8:
                raise ConnectionError("Chrome closed the DevTools connection")
            if op == 9:
                self._frame(10, payload)
            elif op in (0, 1, 2):
                data += payload
                if b0 & 0x80:
                    return json.loads(data.decode("utf-8"))

    def post(self, method, **params):
        """Sends a command without waiting for its answer, as event handlers must."""
        self.last += 1
        self._frame(1, json.dumps({"id": self.last, "method": method, "params": params}).encode("utf-8"))
        return self.last

    def send(self, method, **params):
        mine = self.post(method, **params)
        while True:
            msg = self._message()
            if msg.get("id") == mine:
                if "error" in msg:
                    raise RuntimeError(f"{method} failed: {msg['error'].get('message')}")
                return msg.get("result", {})
            if msg.get("method") in self.handlers:
                self.handlers[msg["method"]](msg.get("params", {}))

    def on(self, event, handler):
        self.handlers[event] = handler


class Page(DevTools):
    """A tab, with what it logged: console errors, uncaught exceptions and failed requests."""

    def __init__(self, url):
        super().__init__(url)
        self.errors = []
        self.on("Runtime.consoleAPICalled", self.console)
        self.on("Runtime.exceptionThrown", lambda p: self.errors.append(f"exception: {described(p['exceptionDetails'])}"))
        self.on("Log.entryAdded", self.log)
        self.send("Runtime.enable")
        self.send("Log.enable")

    def console(self, p):
        if p["type"] in ("error", "assert"):
            self.errors.append(f"console.{p['type']}: " + " ".join(str(a.get("value", a.get("description"))) for a in p["args"]))

    def log(self, p):
        e = p["entry"]
        if e["level"] == "error":
            self.errors.append(f"{e['source']}: {e['text']} {e.get('url', '')}".rstrip())

    def logged(self):
        """Everything logged so far: events come before the answer to a later command."""
        self.js("0")
        return self.errors

    def js(self, expression):
        r = self.send("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in r:
            raise AssertionError(f"{expression}\nthrew {described(r['exceptionDetails'])}")
        return r["result"].get("value")


NOTE_BOX = "document.querySelector('#panel .note-form textarea')"
DESC_BOX = "document.querySelector('#panel textarea[aria-label=\"Description\"]')"
EDIT_DESC = ("[...document.querySelectorAll('#panel button')]"
             ".find((b) => b.title.startsWith('Edit the description') || b.textContent.includes('Add a description')).click()")
NOTE_EDITOR = "document.querySelector('#panel textarea[aria-label=\"Edit note\"]')"
CLOSE_NOTE_EDITOR = f"{NOTE_EDITOR}.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Escape', bubbles: true }}))"
TOASTS = "document.querySelector('#toasts').innerText"
ADD_NOTE = "[...document.querySelectorAll('#panel .note-form button')].find((b) => b.textContent.includes('Add note')).click()"
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


class BrowserSmokeTests(unittest.TestCase):
    """The page in headless Chrome: it loads cleanly, opens a task, saves notes, keeps a note whose save failed, and
    shows what agents change through the CLI."""

    def setUp(self):
        self.chrome = find_chrome(self)
        self.dir = tempfile.mkdtemp(prefix="kanvas-browser-")
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        os.mkdir(os.path.join(self.dir, "demo"))
        self.path = os.path.join(self.dir, "demo", "kanvas.json")
        shutil.copyfile(os.path.join(ROOT, "examples", "sample.json"), self.path)
        self.env = dict(os.environ, KANVAS_STATE_DIR=os.path.join(self.dir, "state"), PYTHONUNBUFFERED="1")
        for var in ("KANVAS_BOARD", "KANVAS_CLEF", "KANVAS_CLEF_FAKE", "CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN"):
            self.env.pop(var, None)
        self.url = self.start_server()
        self.page = self.start_chrome()

    def wait_for(self, what, check, timeout=10, details=lambda: ""):
        deadline = time.monotonic() + timeout
        while True:
            value = check()
            if value:
                return value
            if time.monotonic() > deadline:
                self.fail(f"Waited {timeout} s for {what}. {details()}")
            time.sleep(0.1)

    def until(self, what, expression, timeout=10):
        """Waits until `expression` is true on the page."""
        return self.wait_for(what, lambda: self.page.js(expression), timeout,
                             lambda: f"The page logged: {self.page.errors}. Its panel shows: "
                                     f"{self.page.js('document.querySelector(`#panel`).innerText')!r}")

    def start_server(self):
        log = os.path.join(self.dir, "serve.log")
        with open(log, "w", encoding="utf-8") as out:
            self.server = subprocess.Popen([sys.executable, SCRIPT, "--board", self.path, "serve", "--no-open", "--port", "0"],
                                           cwd=self.dir, env=self.env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
        self.addCleanup(stop, self.server)

        def address():
            if self.server.poll() is not None:
                self.fail(f"serve exited with {self.server.returncode}:\n{read(log)}")
            return re.search(r"^Open (http://\S+)", read(log), re.M)
        return self.wait_for("serve to print its address", address, timeout=30, details=lambda: read(log)).group(1)

    def start_chrome(self):
        log, profile = os.path.join(self.dir, "chrome.log"), os.path.join(self.dir, "chrome")
        with open(log, "w", encoding="utf-8") as out:
            chrome = subprocess.Popen([self.chrome, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={profile}",
                                       "--no-first-run", "--no-default-browser-check", "--no-sandbox",
                                       "--disable-background-networking", "--disable-component-update", "--disable-sync",
                                       "--password-store=basic", "--use-mock-keychain", "--window-size=1280,900", "about:blank"],
                                      stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
        self.addCleanup(stop, chrome)

        # A browser confined to its own /tmp (Chromium as a snap) writes DevToolsActivePort where this test cannot
        # read it, and still prints the address.
        def devtools_port():
            if chrome.poll() is not None:
                self.fail(f"Chrome exited with {chrome.returncode}:\n{read(log)}")
            active = os.path.join(profile, "DevToolsActivePort")
            try:
                lines = read(active).split()
            except OSError:  # not written yet, or on Windows still open for writing
                lines = []
            if len(lines) == 2:
                return lines[0]
            printed = re.search(r"DevTools listening on ws://[^/]+:(\d+)/", read(log))
            return printed and printed.group(1)
        port = self.wait_for("Chrome's DevTools port", devtools_port, timeout=30, details=lambda: read(log))
        lists = f"http://127.0.0.1:{port}/json/list"

        def tab():
            with kanvas.LOCAL.open(lists, timeout=5) as r:
                return next((t["webSocketDebuggerUrl"] for t in json.loads(r.read()) if t["type"] == "page"), None)
        page = Page(self.wait_for("Chrome's first tab", tab))
        self.addCleanup(page.close)
        self.addCleanup(self.close_chrome, page, chrome)
        return page

    def close_chrome(self, page, chrome):
        """Lets Chrome shut down by itself, so it leaves no process behind holding its profile folder."""
        try:
            page.post("Browser.close")
            chrome.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def load(self, hash=""):
        self.page.send("Page.navigate", url=self.url + hash)
        self.until("the board's cards", "document.readyState === 'complete' && !!document.querySelector('[data-id=\"BE-03\"]')")

    def type_note(self, text):
        self.page.js(f"{NOTE_BOX}.focus()")
        self.page.send("Input.insertText", text=text)
        self.page.js(ADD_NOTE)

    def paste_image(self, box):
        """Pastes a 1×1 PNG named "login form.png" into the text field that the expression `box` finds."""
        self.page.js(f"""(() => {{
            const dt = new DataTransfer(), bytes = Uint8Array.from(atob('{PNG}'), (c) => c.charCodeAt(0));
            dt.items.add(new File([bytes], 'login form.png', {{ type: 'image/png' }}));
            {box}.dispatchEvent(new ClipboardEvent('paste', {{ clipboardData: dt, bubbles: true, cancelable: true }}));
        }})()""")

    def open_task(self, tid):
        self.page.js(f"location.hash = {json.dumps(tid)}")
        self.until(f"the panel of {tid}", f"document.querySelector('#panel .cid')?.textContent === {json.dumps(tid)}")

    def edit_note(self, i):
        """Opens the editor of the open task's `i`-th note on screen, and returns its text."""
        self.page.js(f"[...document.querySelectorAll('#panel button.note-btn')][{i}].click()")
        return self.until(f"the editor of note {i}", f"{NOTE_EDITOR}?.value")

    def hold_uploads(self):
        """From now on, image uploads wait until let_upload_through()."""
        self.held = []
        self.page.on("Fetch.requestPaused", lambda p: self.held.append(p["requestId"]))
        self.page.send("Fetch.enable", patterns=[{"urlPattern": "*/api/files"}])

    def wait_for_upload(self):
        def held():
            self.page.logged()  # takes in the events that arrived meanwhile
            return self.held
        self.wait_for("the upload to start", held)

    def let_upload_through(self):
        self.page.post("Fetch.continueRequest", requestId=self.held.pop())

    def notes(self, tid):
        return [n["text"] for n in kanvas.find_task(kanvas.load_board(self.path), tid)["notes"]]

    def cli(self, *args):
        proc = subprocess.run([sys.executable, SCRIPT, "--board", self.path, *args, "--as", "smoke-test"],
                              env=self.env, stdin=subprocess.DEVNULL, capture_output=True)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))

    def test_cli_agents_share_a_server_but_never_a_board_or_inbox(self):
        other = self.open_other_board()
        # Run two copies of a worker with the same agent name from subfolders. No bridge module.
        script = os.path.join(self.dir, "kanvas.py")
        shutil.copyfile(SCRIPT, script)

        def worker(path, label):
            cwd = os.path.join(os.path.dirname(path), "src")
            os.mkdir(cwd)
            log = os.path.join(cwd, "worker.log")
            with open(log, "wb") as out:
                proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "tests", "cli_agent.py"), script, label],
                                        cwd=cwd, env=self.env, stdout=out, stderr=subprocess.STDOUT)
            def check_exit():
                if proc.poll() is None:
                    stop(proc)
                elif proc.returncode:
                    self.fail(f"{label} exited with {proc.returncode}: {read(log)}")
            self.addCleanup(check_exit)
            return proc, log

        def send(label, absent):
            self.load()
            if label == "Beta":
                self.page.js("document.querySelector('#view-board').click()")
                self.until("board view", "document.querySelector('#view-board').getAttribute('aria-pressed') === 'true'")
            self.open_task("FE-04")
            self.until("Send to " + label, f"document.querySelector('#panel').innerText.includes('Send to {label}')")
            self.assertNotIn("Send to " + absent, self.page.js("document.querySelector('#panel').innerText"))
            self.page.js(f"[...document.querySelectorAll('#panel button.send')].find(b => b.innerText.includes('{label}')).click()")

        alpha, beta = worker(self.path, "Alpha"), worker(other, "Beta")
        home = self.url
        send("Alpha", "Beta")
        self.until("the worker's question", "document.querySelector('#panel').innerText.includes('Which theme?')")
        self.until("the acknowledgement", "document.querySelector('#panel .delivery.ok')?.innerText.includes('Alpha got')")
        self.assertEqual(kanvas.find_task(kanvas.load_board(other), "FE-04")["state"], "todo")
        self.url = home.rsplit("/demo/", 1)[0] + "/other/"
        send("Beta", "Alpha")
        self.until("Beta in review", "document.querySelector('#panel').innerText.includes('Ready for your review')")
        self.assertEqual(kanvas.find_task(kanvas.load_board(self.path), "FE-04")["state"], "doing")
        self.url = home
        self.load()
        self.open_task("FE-04")
        self.until("Alpha waiting", "document.querySelector('#panel').innerText.includes('Waiting for your reply')")
        self.type_note("Dark")
        self.until("Alpha in review", "document.querySelector('#panel').innerText.includes('Ready for your review')")
        for (proc, log), path, label in [(alpha, self.path, "Alpha"), (beta, other, "Beta")]:
            self.assertEqual(proc.wait(10), 0, read(log))
            task = kanvas.find_task(kanvas.load_board(path), "FE-04")
            self.assertEqual(task["notes"][-1]["text"], "Finished in " + label)
            self.assertEqual(task["notes"][-1]["by"], "worker")
            with unittest.mock.patch.dict(os.environ, self.env):
                self.assertEqual(kanvas.live_sessions(path), [])
                self.assertEqual(sorted((d["kind"], d["status"]) for d in kanvas.deliveries(path)),
                                 ([("answer", "acked")] if label == "Alpha" else []) + [("work", "acked")])
        self.assertEqual(self.page.logged(), [])

    def test_a_task_opens_saves_a_note_and_shows_agent_changes(self):
        self.load()
        self.assertTrue(self.page.js("document.querySelector('#panel').hidden"))
        self.page.js("location.hash = 'BE-03'")
        self.until("the panel of BE-03", "!document.querySelector('#panel').hidden && "
                                         "document.querySelector('#panel .cid').textContent === 'BE-03'")
        self.assertEqual(self.page.js("document.querySelector('#panel .p-title').value"), "City search endpoint")

        note = "Checked the search: Zürich and São Paulo both resolve."
        self.type_note(note)
        self.wait_for("the note in kanvas.json", lambda: note in self.notes("BE-03"))
        self.until("the saved note in the panel", f"document.querySelector('#panel').innerText.includes({json.dumps(note)})"
                                                  f" && {NOTE_BOX}.value === ''")

        self.cli("note", "BE-03", "Agent note from the CLI")
        self.cli("start", "FE-04")
        self.until("the agent's note and start", "document.querySelector('#panel').innerText.includes('Agent note from the CLI')"
                                                 " && document.querySelector('[data-id=\"FE-04\"]').classList.contains('s-doing')",
                   timeout=5)
        self.assertEqual(self.page.logged(), [])

    def test_a_task_started_in_the_board_names_the_human_until_an_agent_takes_it_over(self):
        self.load()
        self.open_task("FE-04")
        self.page.js("document.querySelector('#panel .now-actions button.primary').click()")
        task = lambda: kanvas.find_task(kanvas.load_board(self.path), "FE-04")
        self.wait_for("the start in kanvas.json", lambda: task()["state"] == "doing")
        self.assertEqual(task()["started"]["by"], "human")
        self.assertEqual(self.notes("FE-04"), ["Started in the board."])
        foot = "document.querySelector('.card[data-id=\"FE-04\"] .card-foot')"
        self.until("the human on the card", f"{foot}.innerText.includes('human') && !{foot}.querySelector('.live')")
        self.until("the hint to hand it over", "document.querySelector('#panel .now').innerText.includes('You started it')")

        self.cli("start", "FE-04", "-m", "Plan: add the toggle")
        self.until("the agent on the card", f"{foot}.innerText.includes('smoke-test') && !!{foot}.querySelector('.live')")
        self.until("the panel without the hint", "!document.querySelector('#panel .now').innerText.includes('You started it')")
        self.assertEqual(self.page.logged(), [])

    def card_menu(self, tid):
        """Right-clicks the card of `tid` and returns its menu's text."""
        card = f"document.querySelector('.card[data-id={json.dumps(tid)}]')"
        self.page.js(f"""(() => {{ const r = {card}.getBoundingClientRect();
            {card}.dispatchEvent(new MouseEvent('contextmenu', {{ bubbles: true, cancelable: true, clientX: r.left + 20, clientY: r.top + 10 }})); }})()""")
        return self.until(f"the menu of {tid}", "document.querySelector('.ctx-menu')?.innerText")

    def click_in_menu(self, text):
        self.page.js(f"[...document.querySelectorAll('.ctx-menu button')].find((b) => b.innerText.includes({json.dumps(text)})).click()")

    def test_the_card_menu_makes_yolo_stop_before_a_task_of_its_chain_and_do_it_again(self):
        self.load()
        self.assertIn("YOLO up to here…", self.card_menu("LN-02"))
        self.click_in_menu("YOLO up to here")
        self.until("the YOLO dialog", "!!document.querySelector('dialog.dlg .yolo-choices input[value=on]:checked')")
        self.page.js("document.querySelector('dialog.dlg button[value=ok]').click()")
        board = lambda: kanvas.load_board(self.path)
        self.wait_for("YOLO in kanvas.json", lambda: kanvas.find_task(board(), "LN-02").get("yolo"))

        menu = self.card_menu("FE-03")
        self.assertIn("YOLO up to LN-02", menu)
        pressed = "[...document.querySelectorAll('.ctx-menu .yolo-track button')].map((b) => b.innerText.trim() + ':' + b.getAttribute('aria-pressed'))"
        self.assertEqual(self.page.js(pressed), ["Do it too:true", "Stop before:false"])
        self.click_in_menu("Stop before")
        self.wait_for("YOLO to stop before FE-03", lambda: kanvas.find_task(board(), "FE-03").get("yolo_before"))
        cover = kanvas.yolo_cover(board())
        self.assertNotIn("FE-03", cover)
        self.assertEqual((cover["FE-02"], cover["LN-02"]), ("LN-02", "LN-02"))
        self.until("the stop on the card", "document.querySelector('.card[data-id=\"FE-03\"]').classList.contains('yolo-stop')"
                                           " && document.querySelector('.card[data-id=\"FE-03\"] .yolo-tag.stop')?.innerText.includes('STOP')")
        self.card_menu("FE-03")
        self.assertEqual(self.page.js(pressed), ["Do it too:false", "Stop before:true"])
        self.click_in_menu("Do it too")
        self.wait_for("FE-03 back in the chain", lambda: "yolo_before" not in kanvas.find_task(board(), "FE-03"))
        self.assertEqual(kanvas.yolo_cover(board()).get("FE-03"), "LN-02")
        self.assertEqual(self.page.logged(), [])

    def open_other_board(self):
        folder = os.path.join(self.dir, "other")
        os.mkdir(folder)
        path = os.path.join(folder, "kanvas.json")
        shutil.copyfile(self.path, path)
        base = self.url.rsplit("/demo/", 1)[0] + "/"
        kanvas.join_running(base, path)
        return path

    def close_from_menu(self):
        """Close the board from its menu and return what the dialog said."""
        self.until("the close board menu item", """(() => {
            const present = () => [...document.querySelectorAll('[role=menuitem]')].some(b => b.textContent === 'Close current board');
            if (!present()) document.querySelector('.board-title').click();
            return present();
        })()""")
        self.page.js("[...document.querySelectorAll('[role=menuitem]')].find(b => b.textContent === 'Close current board').click()")
        self.until("the close dialog", "!!document.querySelector('dialog[open]')")
        said = self.page.js("document.querySelector('dialog[open]').textContent")
        self.page.js("document.querySelector('dialog[open] button[value=ok]').click()")
        return said

    def test_shortcuts_work_while_the_spacing_slider_has_focus(self):
        self.load()
        press = """(key) => {
            const slider = document.querySelector('#spread'), e = new KeyboardEvent('keydown', { key, bubbles: true, cancelable: true });
            slider.focus();
            slider.dispatchEvent(e);
            return e.defaultPrevented;
        }"""
        self.assertEqual(self.page.js("document.querySelector('#view-graph').getAttribute('aria-pressed')"), "true")
        self.assertFalse(self.page.js(f"({press})('ArrowRight')"), "the arrow keys move the slider")
        self.page.js(f"({press})('b')")
        self.until("the board view", "document.querySelector('#view-board').getAttribute('aria-pressed') === 'true'")

    def test_close_menu_switches_to_another_board_and_keeps_the_file(self):
        self.open_other_board()
        before = read(self.path)
        self.load()
        said = self.close_from_menu()
        self.assertIn("The board file stays in your project", said)
        self.assertNotIn("stop", said)
        self.until("the other board", "location.pathname === '/other/' && !!document.querySelector('.board-title')")
        self.assertEqual(read(self.path), before)
        state = json.loads(read(os.path.join(self.dir, "state", "boards.json")))
        self.assertEqual(state["boards"], [os.path.join(self.dir, "other", "kanvas.json")])
        self.assertIsNone(self.server.poll())

    def test_closing_the_last_board_stops_the_server_cleanly(self):
        before = read(self.path)
        self.load()
        said = self.close_from_menu()
        self.assertIn("It is the last open board, so Kanvas stops too.", said)
        self.assertIn("Close board and stop Kanvas", said)
        self.until("the board closed message", "document.querySelector('#lost').textContent.includes('This board was closed')")
        self.assertEqual(self.server.wait(timeout=10), 0)
        self.assertEqual(read(self.path), before)
        self.assertEqual(json.loads(read(os.path.join(self.dir, "state", "boards.json")))["boards"], [])
        self.assertEqual(self.page.js("document.querySelector('#sync .label').textContent"), "Board closed")

    def test_a_board_closed_elsewhere_shows_a_link_to_open_boards(self):
        self.open_other_board()
        self.load()
        port = urllib.parse.urlsplit(self.url).port
        self.cli("close", "--port", str(port))
        self.until("the closed board banner", "document.querySelector('#lost').textContent.includes('This board was closed')")
        self.assertEqual(self.page.js("document.querySelector('#lost a').getAttribute('href')"), "/")
        self.page.js("document.querySelector('#view-board').click()")
        self.assertEqual(self.page.js("document.querySelector('#sync .label').textContent"), "Board closed")
        self.assertIsNone(self.server.poll())

    def test_closed_tab_does_not_switch_to_another_project_with_the_same_name(self):
        self.open_other_board()
        replacement = os.path.join(self.dir, "new", "demo", "kanvas.json")
        os.makedirs(os.path.dirname(replacement))
        shutil.copyfile(self.path, replacement)
        before = read(replacement)
        self.load("#BE-03")
        port = urllib.parse.urlsplit(self.url).port
        self.cli("close", "--port", str(port))
        url, _ = kanvas.join_running(f"http://127.0.0.1:{port}/", replacement)
        self.assertTrue(url.endswith("/demo-2/"), url)
        self.until("the old tab to stay closed", "document.querySelector('#sync .label').textContent === 'Board closed'")
        self.type_note("This belongs to the original board")
        self.assertEqual(read(replacement), before)
        self.assertEqual(self.page.js("location.pathname"), "/demo/")

    def test_deleting_the_last_board_stops_without_a_browser_poll(self):
        os.remove(self.path)
        self.assertEqual(self.server.wait(timeout=10), 0)
        self.assertEqual(json.loads(read(os.path.join(self.dir, "state", "boards.json")))["boards"], [])

    def test_a_pasted_image_is_kept_next_to_the_board_and_shows_in_the_note(self):
        self.load("#BE-03")
        self.until("the panel of BE-03", "document.querySelector('#panel .cid')?.textContent === 'BE-03'")
        self.page.js(f"{NOTE_BOX}.focus(); document.execCommand('insertText', false, 'Before:');")
        self.paste_image(NOTE_BOX)
        self.until("the note image preview", "document.querySelector('.note-form .image-preview img')?.complete")
        self.assertEqual(self.page.js(f"{NOTE_BOX}.value"), "Before:")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "demo", "kanvas-files")))
        self.page.js(ADD_NOTE)
        text = self.wait_for("the note in kanvas.json", lambda: next((n for n in self.notes("BE-03") if 'kanvas-files/' in n), None))
        self.assertRegex(text, r"^Before:\n!\[login form\]\(kanvas-files/[0-9a-f]{16}\.png\)$")
        ref = re.search(r"\((.*)\)", text).group(1)
        self.assertTrue(os.path.isfile(os.path.join(self.dir, "demo", ref)))
        img = f"document.querySelector('#panel .md img[src=\"{ref}\"]')"
        self.until("the image loaded in the panel", f"{img}?.complete && {img}.naturalWidth === 1")
        self.page.js(f"{img}.click()")
        self.until("the image at full size", "document.querySelector('dialog.lightbox[open] img')?.naturalWidth === 1")
        self.page.js("document.querySelector('dialog.lightbox').click()")
        self.until("the full-size image to close", "!document.querySelector('dialog.lightbox')")
        self.assertEqual(self.page.logged(), [])

    def test_new_task_previews_images_without_uploading_until_created(self):
        self.load()
        self.page.js("document.querySelector('#new-task').click()")
        desc = "document.querySelector('dialog.dlg textarea[name=desc]')"
        self.until("the new task form", f"{desc} !== null")
        self.page.js("document.querySelector('dialog.dlg input[name=title]').value = 'Task with a preview'")
        self.paste_image(desc)
        self.until("the image preview", "document.querySelector('.image-preview img')?.complete")
        self.assertEqual(self.page.js(f"{desc}.value"), "")
        folder = os.path.join(self.dir, "demo", "kanvas-files")
        self.assertFalse(os.path.exists(folder))
        self.page.js("document.querySelector('.image-preview button').click()")
        self.assertFalse(self.page.js("!!document.querySelector('.image-preview')"))
        self.assertFalse(os.path.exists(folder))
        self.paste_image(desc)
        self.page.js("document.querySelector('dialog.dlg button[value=cancel]').click()")
        self.until("the cancelled dialog to close", "!document.querySelector('dialog.dlg')")
        self.assertFalse(os.path.exists(folder))

        self.page.js("document.querySelector('#new-task').click()")
        self.page.js("document.querySelector('dialog.dlg input[name=title]').value = 'Task with a preview'")
        self.paste_image(desc)
        self.until("the image preview again", "document.querySelector('.image-preview img')?.complete")
        self.assertFalse(os.path.exists(folder))
        self.page.js("document.querySelector('dialog.dlg button[value=ok]').click()")
        task = self.wait_for("the task and its image", lambda: next((t for t in kanvas.load_board(self.path)['tasks']
            if t['title'] == 'Task with a preview'), None))
        ref = re.search(r'\((kanvas-files/[^)]+)\)', task['desc']).group(1)
        self.assertTrue(os.path.isfile(os.path.join(self.dir, "demo", ref)))
        self.until("the image displayed in the saved task", "document.querySelector('#panel .md img')?.naturalWidth === 1")

    def test_new_task_keeps_image_and_text_when_upload_fails(self):
        self.load()
        self.page.js("document.querySelector('#new-task').click()")
        desc = "document.querySelector('dialog.dlg textarea[name=desc]')"
        self.page.js("document.querySelector('dialog.dlg input[name=title]').value = 'Retry image'")
        self.page.js(f"{desc}.value = 'Keep this description'")
        self.paste_image(desc)
        self.hold_uploads()
        self.page.js("document.querySelector('dialog.dlg button[value=ok]').click()")
        self.wait_for_upload()
        self.page.post("Fetch.failRequest", requestId=self.held.pop(), errorReason="Failed")
        self.until("the upload error", f"{TOASTS}.includes('Cannot create task')")
        self.assertEqual(self.page.js(f"{desc}.value"), 'Keep this description')
        self.assertTrue(self.page.js("!!document.querySelector('dialog.dlg[open] .image-preview')"))
        self.page.send("Fetch.disable")
        self.page.js("document.querySelector('dialog.dlg button[value=ok]').click()")
        self.wait_for("the task after retry", lambda: any(t['title'] == 'Retry image' and 'kanvas-files/' in t.get('desc', '')
            for t in kanvas.load_board(self.path)['tasks']))

    def test_an_image_that_finishes_uploading_after_another_task_opens_stays_with_its_task(self):
        self.load("#BE-03")
        self.open_task("BE-03")
        self.hold_uploads()

        # Saving a note while changing tasks still attaches it to the original task.
        self.page.js(f"{NOTE_BOX}.focus(); document.execCommand('insertText', false, 'On BE-03:');")
        self.paste_image(NOTE_BOX)
        self.page.js(ADD_NOTE)
        self.wait_for_upload()
        # Leaving the page now would lose the image, which is in no editor yet.
        leave = "(() => { const e = new Event('beforeunload', { cancelable: true }); dispatchEvent(e); return e.defaultPrevented; })()"
        self.assertTrue(self.page.js(leave))
        self.open_task("BE-02")
        self.page.js(f"{NOTE_BOX}.focus(); document.execCommand('insertText', false, 'On BE-02');")
        self.let_upload_through()
        self.wait_for("the image saved on the original task", lambda: any('kanvas-files/' in n for n in self.notes("BE-03")))
        self.assertEqual(self.page.js(f"{NOTE_BOX}.value"), "On BE-02")
        self.open_task("BE-03")
        self.until("the original draft cleared", f"{NOTE_BOX}.value === ''")
        self.assertFalse(self.page.js("!!document.querySelector('.note-form .image-preview')"))

        # The description editor keeps no draft once another task opens, so the image goes nowhere else.
        self.page.js(EDIT_DESC)
        self.until("the description editor of BE-03", f"!!{DESC_BOX}")
        self.paste_image(DESC_BOX)
        self.wait_for_upload()
        self.open_task("BE-02")
        self.page.js(EDIT_DESC)
        self.until("the description editor of BE-02", f"!!{DESC_BOX}")
        before = self.page.js(f"{DESC_BOX}.value")
        self.let_upload_through()
        closed = "The editor closed before the image was ready"
        self.until("the image to land", f"{TOASTS}.includes({json.dumps(closed)}) || {DESC_BOX}.value !== {json.dumps(before)}")
        self.assertEqual(self.page.js(f"{DESC_BOX}.value"), before)
        self.assertIn(closed, self.page.js(TOASTS))
        self.page.send("Fetch.disable")
        self.assertEqual(self.page.logged(), [])

    def test_note_edit_previews_cancel_and_save_on_the_original_note(self):
        self.load("#BE-02")
        older = self.edit_note(1)
        self.paste_image(NOTE_EDITOR)
        self.until("the edit preview", "document.querySelector('.note-edit .image-preview img')?.complete")
        self.assertEqual(self.page.js(f"{NOTE_EDITOR}.value"), older)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "demo", "kanvas-files")))
        self.page.js(CLOSE_NOTE_EDITOR)
        self.until("the cancelled editor", f"!{NOTE_EDITOR}")
        newer = self.edit_note(0)
        self.assertFalse(self.page.js("!!document.querySelector('.note-edit .image-preview')"))
        self.page.js(CLOSE_NOTE_EDITOR)
        self.until("the editor closed", f"!{NOTE_EDITOR}")
        self.assertEqual(self.edit_note(1), older)
        self.assertFalse(self.page.js("!!document.querySelector('.note-edit .image-preview')"))
        self.paste_image(NOTE_EDITOR)
        self.hold_uploads()
        self.page.js("document.querySelector('.note-edit button.primary').click()")
        self.wait_for_upload()
        self.open_task("BE-03")
        self.let_upload_through()
        self.wait_for("the image saved on the edited note", lambda: any(n.startswith(older) and 'kanvas-files/' in n for n in self.notes("BE-02")))
        self.assertIn(newer, self.notes("BE-02"))
        self.assertFalse(any('kanvas-files/' in n for n in self.notes("BE-03")))
        self.page.send("Fetch.disable")
        self.assertEqual(self.page.logged(), [])

    def test_note_previews_survive_switching_tasks_and_can_be_removed_or_cancelled(self):
        self.load("#BE-03")
        self.paste_image(NOTE_BOX)
        self.until("the image-only note draft", "document.querySelector('.note-form.filled .image-preview img')?.complete")
        self.assertTrue(self.page.js("(() => { const e = new Event('beforeunload', { cancelable: true }); dispatchEvent(e); return e.defaultPrevented; })()"))
        self.open_task("BE-02")
        self.assertFalse(self.page.js("!!document.querySelector('.note-form .image-preview')"))
        self.cli("note", "BE-03", "An agent update while the preview is unsaved")
        self.open_task("BE-03")
        self.until("the retained image preview", "document.querySelector('.note-form .image-preview img')?.complete")
        self.until("the agent update", "document.querySelector('#panel').innerText.includes('An agent update while the preview is unsaved')")
        self.page.js("document.querySelector('.note-form .image-preview button').click()")
        self.assertFalse(self.page.js("!!document.querySelector('.note-form .image-preview')"))
        self.paste_image(NOTE_BOX)
        self.page.js("[...document.querySelectorAll('.note-form button')].find(b => b.textContent === 'Cancel').click()")
        self.assertFalse(self.page.js("!!document.querySelector('.note-form .image-preview')"))
        self.assertEqual(self.page.js(f"{NOTE_BOX}.value"), "")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "demo", "kanvas-files")))
        # An image-only note is also a valid note.
        self.paste_image(NOTE_BOX)
        self.page.js(ADD_NOTE)
        self.wait_for("the image-only note", lambda: any(n.startswith('![login form]') for n in self.notes("BE-03")))
        self.until("the saved preview cleared", "!document.querySelector('.note-form .image-preview')")
        self.assertEqual(self.page.logged(), [])

    def test_dropped_note_image_saves_once_with_ctrl_enter(self):
        self.load("#BE-03")
        self.page.js(f"""(() => {{
            const dt = new DataTransfer(), bytes = Uint8Array.from(atob('{PNG}'), c => c.charCodeAt(0));
            dt.items.add(new File([bytes], 'dropped.png', {{ type: 'image/png' }}));
            {NOTE_BOX}.dispatchEvent(new DragEvent('drop', {{ dataTransfer: dt, bubbles: true, cancelable: true }}));
        }})()""")
        self.until("the dropped image preview", "document.querySelector('.note-form .image-preview img')?.complete")
        self.assertFalse(os.path.exists(os.path.join(self.dir, "demo", "kanvas-files")))
        self.page.js(f"""(() => {{
            const box = {NOTE_BOX};
            for (let i = 0; i < 2; i++) box.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Enter', ctrlKey: true, bubbles: true }}));
        }})()""")
        self.wait_for("the dropped image saved", lambda: any('![dropped]' in n for n in self.notes("BE-03")))
        self.until("the draft cleared", "!document.querySelector('.note-form .image-preview')")
        self.assertEqual(len([n for n in self.notes("BE-03") if '![dropped]' in n]), 1)
        self.assertEqual(self.page.logged(), [])

    def test_note_upload_failure_keeps_preview_and_text_for_retry(self):
        self.load("#BE-03")
        self.page.js(f"{NOTE_BOX}.focus(); document.execCommand('insertText', false, 'Keep this note');")
        self.paste_image(NOTE_BOX)
        self.hold_uploads()
        self.page.js(ADD_NOTE)
        self.wait_for_upload()
        self.page.post("Fetch.failRequest", requestId=self.held.pop(), errorReason="Failed")
        self.until("the upload failure", f"{TOASTS}.includes('Cannot add note')")
        self.assertEqual(self.page.js(f"{NOTE_BOX}.value"), "Keep this note")
        self.assertTrue(self.page.js("!!document.querySelector('.note-form .image-preview')"))
        self.page.send("Fetch.disable")
        self.page.js(ADD_NOTE)
        text = self.wait_for("the note after retry", lambda: next((n for n in self.notes("BE-03") if n.startswith('Keep this note')), None))
        self.assertEqual(text.count('![login form]'), 1)

    def test_new_note_failed_board_save_keeps_images_after_switching_tasks(self):
        self.load("#BE-03")
        self.paste_image(NOTE_BOX)
        held = []
        self.page.on("Fetch.requestPaused", lambda p: held.append(p["requestId"])
                     if p["request"]["method"] == "PUT" else self.page.post("Fetch.continueRequest", requestId=p["requestId"]))
        self.page.send("Fetch.enable", patterns=[{"urlPattern": "*/api/board"}])
        self.page.js(ADD_NOTE)
        self.wait_for("the board save", lambda: (self.page.logged(), held)[1])
        self.open_task("BE-02")
        self.page.js(f"{NOTE_BOX}.focus(); document.execCommand('insertText', false, 'Another draft');")
        self.page.post("Fetch.failRequest", requestId=held.pop(), errorReason="Failed")
        self.until("the failed save", f"{TOASTS}.includes('Not saved:')")
        self.assertEqual(self.page.js(f"{NOTE_BOX}.value"), "Another draft")
        self.page.send("Fetch.disable")
        self.open_task("BE-03")
        self.until("the image preview retained", "!!document.querySelector('.note-form .image-preview') && !document.querySelector('.note-form button.primary').disabled")
        self.page.js(ADD_NOTE)
        text = self.wait_for("the image note after retry", lambda: next((n for n in self.notes("BE-03") if 'kanvas-files/' in n), None))
        self.assertEqual(text.count('![login form]'), 1)
        self.assertEqual(len([n for n in self.notes("BE-03") if 'kanvas-files/' in n]), 1)

    def test_note_edit_upload_failure_keeps_images_and_text(self):
        self.load("#BE-02")
        original = self.edit_note(0)
        self.paste_image(NOTE_EDITOR)
        self.hold_uploads()
        self.page.js("document.querySelector('.note-edit button.primary').click()")
        self.wait_for_upload()
        self.page.post("Fetch.failRequest", requestId=self.held.pop(), errorReason="Failed")
        self.until("the edit upload failure", f"{TOASTS}.includes('Cannot save note')")
        self.assertEqual(self.page.js(f"{NOTE_EDITOR}.value"), original)
        self.assertTrue(self.page.js("!!document.querySelector('.note-edit .image-preview')"))
        self.page.send("Fetch.disable")
        self.page.js("document.querySelector('.note-edit button.primary').click()")
        text = self.wait_for("the edited note after retry", lambda: next((n for n in self.notes("BE-02") if 'kanvas-files/' in n), None))
        self.assertEqual(text.count('![login form]'), 1)

    def test_note_edit_failed_board_save_keeps_its_preview_for_retry(self):
        self.load("#BE-02")
        original = self.edit_note(0)
        self.paste_image(NOTE_EDITOR)
        self.page.on("Fetch.requestPaused", lambda p: self.page.post("Fetch.failRequest", requestId=p["requestId"], errorReason="Failed")
                     if p["request"]["method"] == "PUT" else self.page.post("Fetch.continueRequest", requestId=p["requestId"]))
        self.page.send("Fetch.enable", patterns=[{"urlPattern": "*/api/board"}])
        self.page.js("document.querySelector('.note-edit button.primary').click()")
        self.until("the save failure", f"{TOASTS}.includes('Not saved:')")
        self.until("the preview restored to the editor", f"{NOTE_EDITOR}?.value === {json.dumps(original)} && !!document.querySelector('.note-edit .image-preview')")
        self.assertIn(original, self.notes("BE-02"))
        self.page.send("Fetch.disable")
        self.until("the retry controls", "!document.querySelector('.note-edit .row-end').inert")
        self.page.js("document.querySelector('.note-edit button.primary').click()")
        text = self.wait_for("the edited note after retry", lambda: next((n for n in self.notes("BE-02") if 'kanvas-files/' in n), None))
        self.assertEqual(text.count('![login form]'), 1)
        self.until("the editor closed after success", f"!{NOTE_EDITOR}")

    def test_a_failed_save_gives_the_typed_note_back(self):
        self.load("#BE-03")
        self.until("the panel of BE-03", "document.querySelector('#panel .cid')?.textContent === 'BE-03'")
        self.assertEqual(self.page.logged(), [])
        before = self.notes("BE-03")

        refusal = base64.b64encode(json.dumps({"error": "the disk is full"}).encode("utf-8")).decode("ascii")

        def refuse_saves(p):
            if p["request"]["method"] == "PUT":
                self.page.post("Fetch.fulfillRequest", requestId=p["requestId"], responseCode=500, body=refusal,
                               responseHeaders=[{"name": "Content-Type", "value": "application/json"}])
            else:
                self.page.post("Fetch.continueRequest", requestId=p["requestId"])
        self.page.on("Fetch.requestPaused", refuse_saves)
        self.page.send("Fetch.enable", patterns=[{"urlPattern": "*/api/board"}])
        note = "A note typed while saving fails."
        self.type_note(note)
        self.until("the save failure", f"{TOASTS}.includes('Not saved: the disk is full')")
        self.until("the note back in its box", f"{NOTE_BOX}.value === {json.dumps(note)} && !document.querySelector('.note-form button.primary').disabled")
        self.assertIn("Not saved: the disk is full", self.page.js("document.querySelector('#toasts').innerText"))
        self.assertEqual(self.notes("BE-03"), before)
        self.page.send("Fetch.disable")
        self.page.js(ADD_NOTE)
        self.wait_for("the note in kanvas.json once saving works", lambda: self.notes("BE-03") == before + [note])
        # Stopping the server before its answer arrives would leave the page unsure the note was saved, so it keeps it.
        self.until("the saved note on the page", f"document.querySelector('#panel .p-body').innerText.includes({json.dumps(note)}) && {NOTE_BOX}.value === ''")

        stop(self.server)
        self.until("the lost connection banner", "!document.querySelector('#lost').hidden")
        lost = "A note typed while Kanvas is stopped."
        self.type_note(lost)
        self.until("the note back in its box", f"{NOTE_BOX}.value === {json.dumps(lost)}")
        self.assertIn("Not saved", self.page.js("document.querySelector('#toasts').innerText"))
        self.assertEqual(self.notes("BE-03"), before + [note])
        self.assertEqual([e for e in self.page.logged() if not e.startswith("network: ")], [])


if __name__ == "__main__":
    unittest.main()


class AgentNoticeBrowserTests(BrowserSmokeTests):
    """Every button that tells the agent something, clicked in the page: each saved click becomes one notice for the
    connected agent session, of the right kind."""

    def setUp(self):
        super().setUp()
        self.session = {"id": "s-" + "a" * 12, "label": "Test agent", "tool": "claude-code", "since": time.time(),
                        "beat": time.time() + 3600}  # stays live for the whole test
        with self.state():
            os.makedirs(os.path.join(kanvas.agents_dir(self.path), "sessions"))
            with open(os.path.join(kanvas.agents_dir(self.path), "sessions", self.session["id"] + ".json"), "w") as f:
                json.dump(self.session, f)

    def state(self):
        return unittest.mock.patch.dict(os.environ, {"KANVAS_STATE_DIR": self.env["KANVAS_STATE_DIR"]})

    def notices(self):
        with self.state():
            return [(d["kind"], d["task"]) for d in reversed(kanvas.deliveries(self.path))]

    def told(self, *expected):
        """Waits until the notices since the last call are `expected`, in order."""
        seen = getattr(self, "seen", 0)
        self.wait_for(f"the notices {expected}", lambda: len(self.notices()) >= seen + len(expected), timeout=10,
                      details=lambda: f"Notices so far: {self.notices()[seen:]}")
        time.sleep(0.3)  # a click must not tell the agent twice
        got = self.notices()[seen:]
        self.seen = len(self.notices())
        self.assertEqual(got, list(expected))
        with self.state():
            for d in kanvas.deliveries(self.path)[:len(expected)]:
                self.assertEqual(d["session"], self.session["id"])

    def click(self, text, where="#panel"):
        self.page.js(f"[...document.querySelectorAll({json.dumps(where + ' button')})]"
                     f".find((b) => b.innerText.trim().startsWith({json.dumps(text)})).click()")

    def confirm(self, text=None):
        """Fills in the open dialog's text field, if any, and confirms it."""
        self.until("the dialog", "!!document.querySelector('dialog.dlg[open]')")
        if text is not None:
            self.page.js(f"document.querySelector('dialog.dlg [name=text]').value = {json.dumps(text)}")
        self.page.js("document.querySelector('dialog.dlg form').requestSubmit(document.querySelector('dialog.dlg button[value=ok]'))")

    def task(self, tid):
        return kanvas.find_task(kanvas.load_board(self.path), tid)

    def cli(self, *args):
        with self.state(), unittest.mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(kanvas.main(["--board", self.path, *args]), 0)

    def test_started_work_waits_for_an_agent_and_needs_one(self):
        """On a board that works with agents, a task started in the board says it waits for an agent until one takes
        it over, and Start is refused while no agent session is connected: nobody would work on it."""
        self.load()
        self.open_task("FE-04")
        self.click("Start", "#panel .now-actions")
        self.told(("start", "FE-04"))
        badge = "document.querySelector('.card[data-id=\"FE-04\"] .badge')"
        self.until("the card waiting for an agent", f"{badge}?.innerText === 'Waiting for agent'")
        self.until("the panel saying so", "document.querySelector('#panel .now').innerText.includes('Waiting for an agent')")
        self.cli("start", "FE-04", "--as", "codex")
        self.until("the card in progress once an agent takes it", f"{badge}?.innerText === 'Doing'")
        self.cli("pause", "FE-04", "--as", "codex", "-m", "Later")
        with self.state():
            os.remove(os.path.join(kanvas.agents_dir(self.path), "sessions", self.session["id"] + ".json"))
        self.open_task("FE-04")
        self.until("the panel to say no agent is connected", "document.querySelector('#panel').innerText.includes('No agent session is connected')")
        self.click("Start", "#panel .now-actions")
        self.until("the refusal", "[...document.querySelectorAll('.toast')].some((x) => x.innerText.includes('FE-04 not started'))")
        time.sleep(0.5)
        self.assertEqual(self.task("FE-04")["state"], "todo", "nothing started")

    def test_proposal_buttons(self):
        self.load()
        self.open_task("BE-05")
        self.click("Approve")
        self.told(("approved", "BE-05"))
        self.open_task("FE-05")
        self.click("Ask for changes")
        self.confirm("Name the stale banner text")
        self.told(("changes", "FE-05"))
        self.open_task("LN-03")
        self.click("Reject")
        self.confirm()
        self.told(("rejected", "LN-03"))
        self.assertEqual(self.page.logged(), [])

    def test_work_buttons(self):
        self.load()
        self.open_task("FE-04")
        self.until("the session's send button", "document.querySelector('#panel').innerText.includes('Send to Test agent')")
        self.click("Send to Test agent")
        self.told(("work", "FE-04"))
        self.click("Start", "#panel .now-actions")
        self.told(("start", "FE-04"))
        self.click("Pause")
        self.told(("paused", "FE-04"))
        self.open_task("BE-03")
        self.until("the hint that BE-03 may be abandoned", "document.querySelector('#panel .now-hint.idle')?.innerText.includes('Nothing happened on it for')")
        self.click("Send to review")
        self.told(("moved", "BE-03"))
        self.open_task("FE-02")
        self.click("Mark done")
        self.told(("moved", "FE-02"))
        self.assertEqual(self.page.logged(), [])

    def test_review_buttons(self):
        self.load()
        self.open_task("BE-02")
        self.click("Send back")
        self.confirm("Cap the retries at 5")
        self.told(("sent_back", "BE-02"))
        self.cli("start", "BE-02")
        self.cli("finish", "BE-02", "-m", "Capped at 5")
        self.until("BE-02 in review", "document.querySelector('.card[data-id=\"BE-02\"]').classList.contains('s-review')")
        self.click("Mark done")
        self.told(("accepted", "BE-02"))
        self.click("Reopen")
        self.told(("reopened", "BE-02"))
        self.assertEqual(self.page.logged(), [])

    def test_notes_answers_and_edits(self):
        self.load()
        self.open_task("BE-03")
        self.type_note("Use the Open-Meteo geocoding API")
        self.told(("note", "BE-03"))
        self.edit_note(0)
        self.page.js(f"{NOTE_EDITOR}.value = 'Use the Open-Meteo geocoding API, cached'")
        self.page.js(f"{NOTE_EDITOR}.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Enter', ctrlKey: true, bubbles: true }}))")
        self.told(("note", "BE-03"))
        self.cli("ask", "BE-03", "Which cache lifetime?")
        self.until("the question", "document.querySelector('#panel').innerText.includes('Waiting for your reply')")
        self.type_note("One hour")
        self.told(("answer", "BE-03"))
        self.page.js(EDIT_DESC)
        self.until("the description editor", f"!!{DESC_BOX}")
        self.page.js(f"{DESC_BOX}.focus()")
        self.page.send("Input.insertText", text=" Max 8 results.")
        self.page.js(f"{DESC_BOX}.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Enter', ctrlKey: true, bubbles: true }}))")
        self.told(("edited", "BE-03"))
        self.assertEqual(self.page.logged(), [])

    def test_yolo_buttons(self):
        self.load()
        self.card_menu("LN-02")
        self.click_in_menu("YOLO up to here")
        self.confirm()
        self.told(("yolo_on", "LN-02"))  # one notice: not one per proposal it approves or review it closes
        self.card_menu("FE-03")
        self.click_in_menu("Stop before")
        self.told(("yolo_before", "FE-03"))
        self.open_task("LN-02")
        self.click("Turn off")
        self.told(("yolo_off", "LN-02"))
        self.assertEqual(self.page.logged(), [])

    def test_new_and_deleted_tasks(self):
        self.load()
        self.page.js("document.querySelector('#new-task').click()")
        self.until("the new task dialog", "!!document.querySelector('dialog.dlg[open] [name=title]')")
        self.page.js("document.querySelector('dialog.dlg [name=title]').value = 'Cache warmup'")
        self.confirm()
        self.told(("created", "G-01"))
        self.card_menu("G-01")
        self.click_in_menu("Delete")
        self.confirm()
        self.told(("deleted", "G-01"))
        self.assertEqual(self.page.logged(), [])


class ClefBrowserTests(AgentNoticeBrowserTests):
    """The board with Clef on, answering from a fake table (KANVAS_CLEF_FAKE): nothing leaves the computer."""

    FAKE = {"rules": [{"question": "needs:BE-05", "state": 'planned:\nFE-05 "', "answer": {"type": "noul", "noul": 0.82}},
                      {"question": "needs:FE-04", "state": 'planned:\nFE-05 "', "answer": {"type": "noul", "noul": 0.75}},
                      {"question": "repeats:BE-05", "state": 'A new proposal:\nG-01 "', "answer": {"type": "noul", "noul": 0.77}},
                      {"question": "clash:FE-02", "state": 'The task:\nFE-04 "', "answer": {"type": "noul", "noul": 0.8}}],
            "default": {"type": "noul", "noul": 0.1}}
    TIP = "#panel .clef-tip[data-clef={}]"

    def start_server(self):
        fake = os.path.join(self.dir, "clef.json")
        with open(fake, "w", encoding="utf-8") as f:
            json.dump(self.FAKE, f)
        self.env["KANVAS_CLEF_FAKE"] = fake
        return super().start_server()

    def test_with_clef_on_the_agent_hears_of_a_note_as_without_it(self):
        self.assertIn("Clef: on, answering from the fake table", read(os.path.join(self.dir, "serve.log")))
        self.load()
        self.open_task("BE-03")
        self.type_note("Does the geocoding API need a key?")
        self.told(("note", "BE-03"))
        with self.state():
            [d] = kanvas.deliveries(self.path)
            text = kanvas.event_message(d, kanvas.load_board(self.path))
        self.assertNotIn("clef", d)
        self.assertIn("> Does the geocoding API need a key?", text)
        self.assertNotIn("Clef", text)
        self.assertEqual(self.page.logged(), [])

    def tip(self, tid):
        return f"document.querySelector({json.dumps(self.TIP.format(tid))})"

    def test_the_panel_shows_adds_and_dismisses_suggested_dependencies(self):
        self.load()
        self.open_task("FE-05")
        self.click("Approve")
        self.told(("approved", "FE-05"))
        self.until("Clef's suggestion", f"{self.tip('BE-05')}?.innerText.includes('Clef: may need BE-05 first, 82 %')")
        self.until("the second suggestion", f"{self.tip('FE-04')}?.innerText.includes('Clef: may need FE-04 first, 75 %')")
        self.assertEqual(self.task("FE-05")["deps"], ["FE-02"], "nothing is added without a click")
        self.click("Add dependency", self.TIP.format("BE-05"))
        self.wait_for("BE-05 among FE-05's dependencies", lambda: "BE-05" in self.task("FE-05")["deps"])
        self.until("the added suggestion to go", f"!{self.tip('BE-05')}")
        self.click("Dismiss", self.TIP.format("FE-04"))
        self.until("the dismissed suggestion to go", f"!{self.tip('FE-04')}")
        with self.state():
            self.wait_for("the dismissal to be kept", lambda: kanvas.clef_store(self.path)["dismissed"]["deps"].get("FE-05") == ["FE-04"])
        self.load()
        self.open_task("FE-05")
        time.sleep(2.5)  # a few polls of api/clef
        self.assertTrue(self.page.js(f"!{self.tip('FE-04')} && !{self.tip('BE-05')}"), "neither comes back")
        self.assertEqual(self.task("FE-05")["deps"], ["FE-02", "BE-05"])
        self.assertEqual(self.page.logged(), [])

    def test_clef_suggests_an_order_for_work_that_would_collide(self):
        self.load()
        self.open_task("FE-04")
        self.click("Start")
        self.until("the order suggestion", f"{self.tip('FE-02')}?.innerText.includes('Clef: may change the same code as FE-02 (in progress), 80 %')")
        self.assertTrue(self.page.js(f"!{self.tip('FE-02')}.innerText.includes('Do after FE-02')"), "FE-04 is in progress already")
        self.open_task("FE-02")
        self.until("the same pair on FE-02", f"{self.tip('FE-04')}?.innerText.includes('may change the same code as FE-04')")
        self.click("Not a clash", self.TIP.format("FE-04"))
        self.until("the dismissed pair to go", f"!{self.tip('FE-04')}")
        with self.state():
            self.wait_for("the dismissal to be kept", lambda: kanvas.clef_store(self.path)["dismissed"]["order"].get("FE-04") == ["FE-02"])
        self.assertEqual(self.task("FE-04")["deps"], ["FE-01"], "nothing is added without a click")
        self.assertEqual(self.page.logged(), [])

    def test_two_clashing_tasks_in_progress_are_ordered_in_one_click(self):
        self.load()
        self.open_task("FE-04")
        self.click("Start")
        self.until("the order suggestion", f"{self.tip('FE-02')}?.innerText.includes('Pause, do after FE-02')")
        self.click("Pause, do after FE-02", self.TIP.format("FE-02"))
        self.wait_for("FE-04 paused and waiting for FE-02",
                      lambda: (lambda t: t["state"] == "todo" and "FE-02" in t["deps"])(self.task("FE-04")))
        self.until("the pair to go", f"!{self.tip('FE-02')}")
        self.told(("start", "FE-04"), ("paused", "FE-04"))
        self.assertEqual(self.page.logged(), [])

    def test_start_and_yolo_warn_about_unreviewed_suggestions(self):
        self.load()
        self.open_task("FE-05")
        self.click("Approve")
        alert = "document.querySelector('.card[data-id=\"FE-05\"] .clef-alert')"
        self.until("the alert on the card", f"{alert}?.getAttribute('aria-label') === '2 Clef suggestions to review'")
        self.until("the line above Start", "document.querySelector('#panel .now-hint.clef-warn')?.innerText.includes('2 Clef suggestions for this task wait below')")
        self.click("YOLO up to here", "#panel .now")
        self.until("the YOLO dialog", "!!document.querySelector('dialog.dlg[open]')")
        self.assertIn("has Clef suggestions you have not reviewed: FE-05", self.page.js("document.querySelector('dialog.dlg .clef-warn').innerText"))
        self.page.js("document.querySelector('dialog.dlg button[value=cancel]').click()")
        self.assertFalse(self.task("FE-05").get("yolo"), "the warning never decides for the human")
        self.click("Add dependency", self.TIP.format("BE-05"))
        self.until("one suggestion left", f"{alert}?.getAttribute('aria-label') === '1 Clef suggestion to review'")
        self.click("Dismiss", self.TIP.format("FE-04"))
        self.until("no alert once both are reviewed", f"!{alert} && !document.querySelector('#panel .now-hint.clef-warn')")
        self.assertEqual(self.page.logged(), [])

    def test_rejecting_a_repeat_hands_its_dependents_to_the_task_it_repeats(self):
        self.load()
        self.cli("propose", "-", "Retry Open-Meteo requests when they fail", "Up to three retries with backoff.")
        self.cli("propose", "-", "Tests for the retries", "Unit tests of the retry loop.", "--deps", "G-01")
        self.until("the agent's proposals", "!!document.querySelector('.card[data-id=\"G-02\"]')")
        self.open_task("G-01")
        self.until("Clef's flag", f"{self.tip('BE-05')}?.innerText.includes('Clef: may repeat BE-05, 77 %')")
        self.click("Reject")
        self.until("the offer to rewire", "document.querySelector('dialog.dlg[open] .clef-rewire input')?.checked === true")
        self.assertIn('Make G-02 depend on BE-05 "Retry failed upstream calls" instead', self.page.js("document.querySelector('dialog.dlg .clef-rewire').innerText"))
        self.confirm()
        self.wait_for("G-01 gone and G-02 waiting for BE-05", lambda: [t["id"] for t in kanvas.load_board(self.path)["tasks"] if t["id"] == "G-01"] == [] and self.task("G-02")["deps"] == ["BE-05"])
        self.assertEqual(self.page.logged(), [])

    def test_a_proposal_that_repeats_a_task_says_so_until_dismissed(self):
        self.load()
        self.cli("propose", "-", "Retry Open-Meteo requests when they fail", "Up to three retries with backoff.")
        self.until("the agent's proposal", "!!document.querySelector('.card[data-id=\"G-01\"]')")
        self.open_task("G-01")
        self.until("Clef's flag", f"{self.tip('BE-05')}?.innerText.includes('Clef: may repeat BE-05, 77 %')")
        self.assertIn("Retry failed upstream calls", self.page.js(f"{self.tip('BE-05')}.innerText"))
        self.click("Dismiss", self.TIP.format("BE-05"))
        self.until("the flag to go", f"!{self.tip('BE-05')}")
        self.load()
        self.open_task("G-01")
        time.sleep(2.5)  # a few polls of api/clef
        self.assertTrue(self.page.js(f"!{self.tip('BE-05')}"), "it does not come back")
        self.assertEqual(self.page.logged(), [])


# The smoke tests run once, in BrowserSmokeTests, and the notice tests once, in AgentNoticeBrowserTests.
for _name in [n for n in vars(BrowserSmokeTests) if n.startswith("test_")]:
    setattr(AgentNoticeBrowserTests, _name, None)
for _name in [n for n in list(vars(BrowserSmokeTests)) + list(vars(AgentNoticeBrowserTests)) if n.startswith("test_")]:
    setattr(ClefBrowserTests, _name, None)


class NewAgentBrowserTests(AgentNoticeBrowserTests):
    """Kanvas started with an agent command: Start with a new agent runs it for the task."""

    def start_server(self):
        self.launched = os.path.join(self.dir, "launched.txt")
        # Python, so the command runs the same under sh and Windows' cmd.
        self.env["KANVAS_AGENT_COMMAND"] = (f'"{sys.executable}" -c "import os; open(r\'{self.launched}\', \'w\')'
                                            f'.write(os.environ[\'KANVAS_TASK\'] + \' \' + os.environ[\'KANVAS_AGENT\'])"')
        return super().start_server()

    def test_start_with_a_new_agent(self):
        self.load()
        self.open_task("FE-04")
        self.until("the button", "document.querySelector('#panel').innerText.includes('Start with a new agent')")
        self.click("Start with a new agent")
        line = self.wait_for("the command to run", lambda: os.path.exists(self.launched) and read(self.launched).strip())
        task, agent = line.split()
        self.assertEqual(task, "FE-04")
        self.until("the panel to say the agent is starting", f"document.querySelector('#panel').innerText.includes('Starting {agent}')")
        self.assertEqual(self.task("FE-04")["state"], "todo", "the agent starts it itself")
        self.assertEqual(self.page.logged(), [])


# The smoke tests run once, in BrowserSmokeTests.
for _name in [n for n in vars(BrowserSmokeTests) if n.startswith("test_")]:
    setattr(AgentNoticeBrowserTests, _name, None)
for _name in [n for n in vars(AgentNoticeBrowserTests) if n.startswith("test_")]:
    setattr(NewAgentBrowserTests, _name, None)
