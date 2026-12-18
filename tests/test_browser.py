"""Smoke tests of kanvas.html in headless Chrome against `kanvas.py serve`. Run with the suite:

    python -m unittest discover -s tests -v

They look for Chrome or Chromium on PATH and in the usual install folders, and skip without one. KANVAS_TEST_CHROME
names the browser to use (a command or a path); when it is set, a missing browser fails the tests instead.
"""

import base64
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
        self.env.pop("KANVAS_BOARD", None)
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

    def test_pr_and_jira_chips_open_their_pages_and_the_panel_shows_the_handover(self):
        self.cli("link", "--jira-site", "https://example.atlassian.net")
        self.cli("link", "BE-03", "--pr", "https://github.com/o/r/pull/42", "--jira", "PE-7")
        self.load()
        chips = "[...document.querySelectorAll('[data-id=\"BE-03\"] a.link-chip')].map((a) => [a.textContent, a.href, a.target])"
        self.until("the chips on the card", f"{chips}.length === 2")
        self.assertEqual(self.page.js(chips), [["PR #42", "https://github.com/o/r/pull/42", "_blank"],
                                               ["PE-7", "https://example.atlassian.net/browse/PE-7", "_blank"]])
        # A chip opens its page and leaves the card alone (the test stops the navigation itself).
        self.page.js("document.addEventListener('click', (e) => { if (e.target.closest('a.link-chip')) e.preventDefault(); }, true)")
        self.page.js("document.querySelector('[data-id=\"BE-03\"] a.link-chip').click()")
        time.sleep(0.3)
        self.assertTrue(self.page.js("document.querySelector('#panel').hidden"))

        self.cli("finish", "BE-03", "-m", "Done", "--handover", "Branch: **feature/search**\n\n- Risk: none")
        self.open_task("BE-03")
        panel_chips = "[...document.querySelectorAll('#panel a.link-chip')].map((a) => a.href)"
        self.until("the chips in the panel", f"{panel_chips}.length === 2")
        self.until("the handover in the panel", "document.querySelector('#panel .handover strong')?.textContent === 'feature/search'")
        self.assertIn("handover", self.page.js("document.querySelector('#panel').innerText").lower())
        self.assertEqual(self.page.logged(), [])

    def test_the_pr_chip_shows_the_status_the_lander_stores_and_still_opens_the_pr(self):
        self.cli("link", "BE-03", "--pr", "https://github.com/o/r/pull/42")
        self.load()
        status = {"state": "draft", "ci": "failed", "greptile": 3, "review": "approved"}
        kanvas.mutate(self.path, lambda b: kanvas.find_task(b, "BE-03").update(pr_status=status))
        chip = "document.querySelector('[data-id=\"BE-03\"] a.link-chip')"
        self.until("the status on the chip", f"{chip}?.textContent === 'PR #42Draft3/5Approved'")
        self.assertEqual(self.page.js(f"[{chip}.href, {chip}.getAttribute('aria-label'), {chip}.querySelectorAll('.pr-mark svg').length]"),
                         ["https://github.com/o/r/pull/42", "PR #42: Draft, CI failed, Greptile 3/5, approved", 3])
        self.open_task("BE-03")
        self.until("the status in the panel", "document.querySelector('#panel a.link-chip .pr-mark.ci-failed') !== null")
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

    QUESTIONS = [
        {"question": "Which database?", "header": "Database", "multiSelect": False, "options": [
            {"label": "Postgres (Recommended)", "description": "Relational, runs everywhere"},
            {"label": "SQLite", "description": "One file next to the app"}]},
        {"question": "Which extras?", "header": "Extras", "multiSelect": True, "options": [
            {"label": "Logging"}, {"label": "Metrics"}]},
    ]
    ASK_FORM = "document.querySelector('#panel .ask-form')"

    def ask_on_fe04(self):
        """FE-04 in progress, waiting for an answer to QUESTIONS, open in the panel."""
        self.cli("start", "FE-04")
        self.cli("ask", "FE-04", "--json", json.dumps(self.QUESTIONS))
        self.load("#FE-04")
        self.until("the answer form", f"!!{self.ASK_FORM}")

    def option(self, question, label):
        return (f"[...document.querySelectorAll('#panel .ask-form fieldset')][{question}]"
                f".querySelector('input[value=\"' + {json.dumps(label)} + '\"]')")

    def last_note(self, tid):
        return kanvas.find_task(kanvas.load_board(self.path), tid)["notes"][-1]

    def test_a_question_with_options_is_answered_from_the_board(self):
        self.ask_on_fe04()
        form = self.page.js(f"{self.ASK_FORM}.innerText")
        for shown in ("Database", "Which database?", "Postgres", "Recommended", "Relational, runs everywhere", "Extras", "Other"):
            self.assertIn(shown, form)
        self.assertNotIn("Postgres (Recommended)", form)
        submit = "[...document.querySelectorAll('#panel .ask-form button')].find((b) => b.textContent.includes('Submit'))"
        self.assertTrue(self.page.js(f"{submit}.disabled"))

        self.page.js(f"{self.option(0, 'Postgres (Recommended)')}.click()")
        self.page.js(f"{self.option(1, 'Logging')}.click()")
        self.page.js(f"[...document.querySelectorAll('#panel .ask-form fieldset')][1].querySelector('input.ask-other-pick').click()")
        self.page.js("[...document.querySelectorAll('#panel .ask-form fieldset')][1].querySelector('input.ask-other-text').focus()")
        self.page.send("Input.insertText", text="Tracing")
        self.until("Submit to be enabled", f"!{submit}.disabled")
        self.page.js(f"{submit}.click()")

        self.wait_for("the answer note", lambda: "answer" in self.last_note("FE-04"))
        note = self.last_note("FE-04")
        self.assertEqual(note["by"], "human")
        self.assertEqual(note["answer"], {"Which database?": "Postgres (Recommended)", "Which extras?": ["Logging", "Tracing"]})
        self.assertIn("Postgres (Recommended)", note["text"])
        self.assertFalse(note["text"].startswith("Question:"))
        board = kanvas.load_board(self.path)
        self.assertIsNone(kanvas.open_question(kanvas.find_task(board, "FE-04")))
        self.assertEqual(read(self.path), kanvas.dumps(board))
        self.cli("check")
        self.until("the form to go", f"!{self.ASK_FORM}")
        self.assertEqual(self.page.logged(), [])

    def test_the_pr_landers_question_on_a_review_card_is_answered_from_the_board(self):
        self.cli("start", "FE-04")
        self.cli("finish", "FE-04", "-m", "Ready")

        def ask(board):
            t = kanvas.find_task(board, "FE-04")
            kanvas.add_note(t, "Question: Post for review? CI is green", "kanvas")
            t["notes"][-1]["ask"] = {"questions": [{"question": "Post for review?", "multiSelect": False,
                                                    "options": [{"label": "Yes"}, {"label": "No"}]}]}
        kanvas.mutate(self.path, ask)
        self.load("#FE-04")
        self.until("the answer form", f"!!{self.ASK_FORM}")
        self.page.js(f"{self.option(0, 'Yes')}.click()")
        self.page.js("[...document.querySelectorAll('#panel .ask-form button')].find((b) => b.textContent.includes('Submit')).click()")
        self.wait_for("the answer note", lambda: "answer" in self.last_note("FE-04"))
        self.assertEqual(self.last_note("FE-04")["answer"], {"Post for review?": "Yes"})
        self.assertEqual(kanvas.find_task(kanvas.load_board(self.path), "FE-04")["state"], "review")
        self.assertEqual(self.page.logged(), [])

    def test_answer_in_terminal_tells_the_agent_to_ask_there(self):
        self.ask_on_fe04()
        self.page.js("[...document.querySelectorAll('#panel button')].find((b) => b.textContent.includes('Answer in terminal')).click()")
        self.wait_for("the answer note", lambda: "answer" in self.last_note("FE-04"))
        self.assertEqual(self.last_note("FE-04")["answer"], "terminal")
        self.assertEqual(self.page.logged(), [])

    def test_picks_survive_live_updates(self):
        self.ask_on_fe04()
        self.page.js(f"{self.option(0, 'SQLite')}.click()")
        self.page.js(f"{self.ASK_FORM}.dataset.old = '1'")
        self.cli("note", "BE-03", "Something unrelated")
        self.until("the panel to re-render", f"{self.ASK_FORM} && !{self.ASK_FORM}.dataset.old")
        self.assertTrue(self.page.js(f"{self.option(0, 'SQLite')}.checked"))

    def test_the_inbox_opens_straight_to_the_answer_form(self):
        self.cli("start", "FE-04")
        self.cli("ask", "FE-04", "--json", json.dumps(self.QUESTIONS))
        self.load()
        self.until("the inbox to count the question", "!!document.querySelector('#inbox b')")
        self.page.js("document.querySelector('#inbox').click()")
        self.until("the inbox row", "!!document.querySelector('.ib-row')")
        self.assertIn("answer here", self.page.js("document.querySelector('.ib-row').innerText"))
        self.page.js("document.querySelector('.ib-row').click()")
        self.until("focus on the first option", f"document.activeElement === {self.option(0, 'Postgres (Recommended)')}")


if __name__ == "__main__":
    unittest.main()
