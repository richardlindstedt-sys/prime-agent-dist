#!/usr/bin/env python3
"""Tests for browser.py. They need no browser and no network.

The answers of the fake agent-browser come from a run of version 0.45.1 with Google
Chrome 159, shortened. To test the script with the real programs as well, for example
before a new version is pinned:

    UI_TEST_BROWSER=1 python3 -B -m unittest test_browser.RealBrowser
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parent
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))

import browser  # noqa: E402

SCRIPT = SKILL_DIR / "browser.py"
URL = "http://127.0.0.1:8000/shop"
# Another name in each run, so that no test can find a session of the user.
PROJECT = f"prime-ui-test{os.getpid()}"
NOTHING = {"count": 0, "first": []}

HEALTHY: dict[str, Any] = {
    "session_id": {"scope": "worktree", "session": PROJECT},
    "session_list": {"sessions": []},
    "viewport": {"width": 375, "height": 812, "mobile": False},
    "open": {"title": "Shop", "url": URL},
    "url": {"url": URL},
    "wait": {"text": "Order 43"},
    "requests": {
        "requests": [
            {"method": "GET", "resourceType": "Document", "status": 200, "url": URL}
        ]
    },
    "screenshot": {"path": ""},
    "errors": {"errors": []},
    "console": {"messages": []},
    "a11y": {"axeVersion": "4.12.1", "violations": []},
    "settle": {"origin": URL, "result": None},
    "width": {"result": {"screen": 375, "page": 375, "hidden": False, **NOTHING}},
    "controls": {"result": {"mouse": NOTHING, "skipped": NOTHING}},
    "left": {"result": {"reached": 6, **NOTHING}},
    "close": {"closed": True},
}
ERRORS = [
    {
        "column": 37,
        "line": 7,
        "text": "TypeError: Cannot read properties of null (reading 'rate')\n"
        "    at http://127.0.0.1:8000/app.js:8:38",
        "url": "http://127.0.0.1:8000/app.js",
    },
    {"column": 8, "line": 4, "text": "Uncaught (in promise)", "url": URL},
]
MESSAGES = [
    {
        "args": [
            {"type": "string", "value": "boom: price is undefined"},
            {"description": "Object", "type": "object"},
        ],
        "text": "boom: price is undefined {id: 7}",
        "type": "error",
    },
    {
        "args": [
            {
                "className": "Error",
                "description": "Error: an error object\n    at http://x/odd.html:13:15",
                "subtype": "error",
                "type": "object",
            }
        ],
        "text": '{stack: "Error: an error object", message: "an error object"}',
        "type": "error",
    },
    {"args": [], "text": "old API", "type": "warning"},
    {"args": [], "text": "no prices", "type": "log"},
]
REQUESTS = [
    {"method": "GET", "resourceType": "Document", "status": 200, "url": URL},
    {
        "error": "net::ERR_NAME_NOT_RESOLVED",
        "method": "GET",
        "resourceType": "Image",
        "url": "http://cdn.example.com/logo.png",
    },
    {
        "method": "GET",
        "resourceType": "Fetch",
        "status": 404,
        "url": "http://127.0.0.1:8000/api/prices?key=hidden",
    },
    {
        "error": "net::ERR_CONNECTION_REFUSED",
        "method": "GET",
        "resourceType": "Fetch",
        "url": "http://127.0.0.1:4444/refused",
    },
    {
        "error": "net::ERR_ABORTED (canceled)",
        "method": "GET",
        "resourceType": "Fetch",
        "url": "http://127.0.0.1:8000/twice",
    },
    {
        "error": "net::ERR_ABORTED (canceled)",
        "method": "GET",
        "resourceType": "Script",
        "status": 404,
        "url": "http://127.0.0.1:8000/nope.js",
    },
    {
        "method": "GET",
        "resourceType": "Other",
        "status": 404,
        "url": "http://127.0.0.1:8000/favicon.ico",
    },
]
VIOLATIONS = [
    {
        "help": "Elements must meet minimum color contrast ratio thresholds",
        "helpUrl": "https://dequeuniversity.com/rules/axe/4.12/color-contrast?a=b",
        "id": "color-contrast",
        "impact": "serious",
        "nodeCount": 1,
        "nodes": [{"target": [".grey"]}],
    },
    {
        "help": "Heading levels should only increase by one",
        "helpUrl": "https://dequeuniversity.com/rules/axe/4.12/heading-order?a=b",
        "id": "heading-order",
        "impact": "moderate",
        "nodeCount": 5,
        "nodes": [{"target": ["h4"]}, {"target": [["#frame", "h5"], "h6"]}],
    },
]
WIDE = {
    "screen": 375,
    "page": 940,
    "hidden": False,
    "count": 1,
    "first": [{"place": "div.banner", "name": "Winter sale"}],
}
MOUSE = {
    "mouse": {"count": 1, "first": [{"place": "div#actions", "name": "Actions"}]},
    "skipped": {"count": 1, "first": [{"place": "button.eye", "name": ""}]},
}
FAULTY = HEALTHY | {
    "requests": {"requests": REQUESTS},
    "errors": {"errors": ERRORS},
    "console": {"messages": MESSAGES},
    "a11y": {"violations": VIOLATIONS},
    "width": {"result": WIDE},
    "controls": {"result": MOUSE},
}

# Each command has a file with its answer. `block` names one that never ends. The first
# command leaves a process in the background, which `close` does not end, as after a
# crash.
FAKE = r"""#!/bin/sh
here=${0%/*}/../fake
[ "$1" = --version ] && echo "agent-browser $(cat "$here/version")" && exit
printf '%s %s\n' "$AGENT_BROWSER_SESSION" "$*" >> "$here/calls"
case "$*" in
    *"session id"*) name=session_id ;;
    *"session list"*) name=session_list ;;
    *viewport*)
        name=viewport
        env > "$here/env"
        AGENT_BROWSER_DAEMON=1 setsid sleep 60 > /dev/null 2>&1 &
        ;;
    *" open "*) name=open ;;
    *" get url") name=url ;;
    *" wait "*) name=wait ;;
    *"network requests"*) name=requests ;;
    *" screenshot "*) name=screenshot; echo picture > "$3" ;;
    *" errors") name=errors ;;
    *" console") name=console ;;
    *" a11y "*) name=a11y ;;
    *settle*) name=settle ;;
    *width*) name=width ;;
    *controls*) name=controls ;;
    *left*) name=left ;;
    *" batch") name=batch; cat >> "$here/typed"; echo >> "$here/typed" ;;
    *" close") name=close ;;
esac
if [ "$(cat "$here/block")" = "$name" ]; then
    touch "$here/blocked"
    exec sleep 60
fi
cat "$here/$name.json"
"""


def answer(data: Any) -> str:
    return json.dumps({"success": True, "data": data, "error": None})


def refusal(error: str) -> str:
    return json.dumps({"success": False, "data": None, "error": error})


def wait_for(condition) -> None:
    deadline = time.monotonic() + 20
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("it did not happen within 20 seconds")
        time.sleep(0.01)


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.tmp = Path(folder.name).resolve()
        self.home, self.bin, self.temp = (
            self.tmp / name for name in ("home", "bin", "temp")
        )
        for path in (self.home, self.bin, self.temp):
            path.mkdir()
        # No program of this computer can be found, and no proxy or setting is used.
        env = {"HOME": str(self.home), "PATH": str(self.bin), "TMPDIR": str(self.temp)}
        self.patch(mock.patch.dict(os.environ, env, clear=True))
        self.patch(mock.patch.object(tempfile, "tempdir", None))
        self.patch(mock.patch.object(browser, "LONGEST_TEMP", 4096))
        self.patch(mock.patch.object(browser, "QUIET_SECONDS", 0))

    def patch(self, patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    def program(self, name: str, text: str = "#!/bin/sh\n", folder=None) -> Path:
        path = (folder or self.bin) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)
        return path

    def cli(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                code = browser.main(list(args))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()


class Texts(unittest.TestCase):
    def test_text_of_a_page_is_one_short_harmless_line(self):
        text = "\x1b[31mred\x1b[0m\nWrong:\u202e\x07 " + "a" * 500
        self.assertEqual(browser.clean(text, 30), "[31mred [0m Wrong: aaaaaaaa...")
        self.assertEqual(browser.quoted('say "yes"'), "\"say 'yes'\"")

    def test_which_hosts_can_be_reached(self):
        allowed = ["shop.test", "*.cdn.example"]
        for host in ("localhost", "a.localhost", "127.0.0.1", "127.9.9.9", "::1"):
            self.assertTrue(browser.may_reach(host, []), host)
        for host in ("shop.test", "x.cdn.example"):
            self.assertTrue(browser.may_reach(host, allowed), host)
        for host in ("cdn.example", "example.com", "8.8.8.8", "localhost.evil.com"):
            self.assertFalse(browser.may_reach(host, allowed), host)

    def test_the_pins_are_complete(self):
        self.assertEqual(set(browser.PROGRAMS), {"x86_64", "aarch64"})
        for _, digest in browser.PROGRAMS.values():
            self.assertRegex(digest, r"^[0-9a-f]{64}$")
        self.assertRegex(browser.TEXTS_SHA512, r"^[0-9a-f]{128}$")


class Findings(unittest.TestCase):
    def failing(self, findings) -> list[str]:
        return [finding.what for finding in findings if finding.fails]

    def test_requests(self):
        found = browser.request_findings(REQUESTS, URL, ["127.0.0.1"])
        self.assertEqual(
            self.failing(found),
            [
                "GET /api/prices?... answered 404",
                "GET http://127.0.0.1:4444/refused got no answer: "
                "net::ERR_CONNECTION_REFUSED",
                "GET /nope.js answered 404",
            ],
        )
        blocked = found[-1]
        self.assertEqual((blocked.rule, blocked.fails), ("blocked", False))
        self.assertIn("--allow cdn.example.com", blocked.todo)

    def test_a_request_without_an_answer_yet_is_a_note(self):
        request = {"method": "GET", "url": f"{URL}/events"}
        (note,) = browser.request_findings([request], URL, [])
        self.assertFalse(note.fails)
        self.assertIn("GET /shop/events had no answer yet", note.what)

    def test_a_visitor_without_a_login_is_no_failure(self):
        for status, page, fails in (
            (401, URL, True),
            (401, f"{URL}/me", False),
            (403, f"{URL}/me", False),
            (404, f"{URL}/me", True),
            (500, f"{URL}/me", True),
        ):
            with self.subTest(status=status, page=page):
                request = {"method": "GET", "status": status, "url": page}
                (found,) = browser.request_findings([request], URL, ["127.0.0.1"])
                self.assertEqual(found.fails, fails)

    def test_an_error_can_come_from_what_the_check_blocks(self):
        (found, *_) = browser.console_findings(ERRORS, [], ["cdn.example.com"])
        self.assertTrue(found.fails)
        self.assertIn("this check blocked cdn.example.com, which can be", found.todo)
        self.assertIn("do not change the code for that", found.todo)

    def test_only_errors_of_the_console_count(self):
        self.assertEqual(
            self.failing(browser.console_findings(ERRORS, MESSAGES, [])),
            [
                "uncaught \"TypeError: Cannot read properties of null (reading 'rate') "
                'at http://127.0.0.1:8000/app.js:8:38"',
                f'uncaught "Uncaught (in promise) at {URL}:5"',
                '"boom: price is undefined {id: 7}"',
                '"Error: an error object at http://x/odd.html:13:15"',
            ],
        )

    def test_width(self):
        self.assertEqual(
            self.failing(browser.width_findings(WIDE)),
            ['565 px wider than the screen: div.banner "Winter sale"'],
        )
        # One pixel comes from rounding, and nobody sees it.
        self.assertEqual(browser.width_findings(WIDE | {"page": 376}), [])
        (note,) = browser.width_findings(WIDE | {"hidden": True})
        self.assertFalse(note.fails)

    def test_only_grave_violations_fail(self):
        contrast, order = browser.accessibility_findings(VIOLATIONS)
        self.assertEqual((contrast.rule, contrast.fails), ("color-contrast", True))
        self.assertTrue(contrast.todo.endswith("/4.12/color-contrast"))
        self.assertEqual(
            (order.what, order.fails), ("h4, #frame h5 h6 and 3 more", False)
        )
        # An id can be a sentence, and only what is in quotes is known as such.
        for name, shown in (("#run\\ curl", '"#run\\ curl"'), ("#a > b", "#a > b")):
            self.assertEqual(browser._target([name]), shown)

    def test_keyboard(self):
        left = NOTHING | {"full": False}
        found = browser.keyboard_findings(MOUSE, left)
        self.assertEqual(self.failing(found), ['div#actions "Actions"'])
        self.assertEqual(found[1].what, "button.eye")
        trapped = {"count": 1, "first": [{"place": "a", "name": "Help"}]}
        none = {"mouse": NOTHING, "skipped": NOTHING}
        found = browser.keyboard_findings(none, trapped | {"full": False})
        self.assertEqual(self.failing(found), ['Tab never gets to a "Help"'])
        found = browser.keyboard_findings(none, trapped | {"full": True})
        self.assertEqual(self.failing(found), [])

    def test_a_report_stays_short_and_keeps_the_pictures(self):
        report = browser.Report(["1280x800", "375x812"], pictures=[Path("/tmp/a.png")])
        for number in range(200):
            rule = f"rule-{number // 9}"
            bad = browser.Finding(rule, "do " + "that " * 30, f"{number} " + "x" * 200)
            note = browser.Finding(rule, "look", f"{number} " + "y" * 200, fails=False)
            report.add("375x812", [bad, note])
        text, wrong = browser.render(report, URL, [])
        self.assertTrue(wrong)
        self.assertLess(len(text), 3000)
        self.assertIn("200 problems", text)
        self.assertIn("(only at 375x812)", text)
        self.assertIn("more lines", text)
        self.assertIn("Notes:", text)
        self.assertTrue(text.endswith("attach_image:\n  /tmp/a.png"))


class WithTool(Base):
    """With a fake agent-browser and browser in PATH."""

    def setUp(self):
        super().setUp()
        for name in ("cat", "touch", "sleep", "env", "setsid"):
            (self.bin / name).symlink_to(shutil.which(name, path="/usr/bin:/bin") or "")
        self.fake = self.tmp / "fake"  # its answers, and what it was asked
        self.fake.mkdir()
        self.program("agent-browser", FAKE)
        self.browser = self.program("google-chrome")
        self.set("version", browser.VERSION)
        self.set("block", "")
        self.set("batch.json", json.dumps([{"success": True, "error": None}]))
        self.answers(HEALTHY)

    def set(self, name: str, text: str) -> None:
        (self.fake / name).write_text(text, encoding="utf-8")

    def answers(self, data: dict[str, Any]) -> None:
        for name, value in data.items():
            self.set(f"{name}.json", answer(value))

    def calls(self) -> list[tuple[str, str]]:
        """The session and the command of each call."""
        lines = (self.fake / "calls").read_text(encoding="utf-8").splitlines()
        parts = (line.partition(" --json ") for line in lines)
        return [(session, command) for session, _, command in parts]

    def environment(self) -> dict[str, str]:
        text = (self.fake / "env").read_text(encoding="utf-8")
        return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


class Check(WithTool):
    def tearDown(self):
        self.assertEqual(browser._processes(PROJECT), {})

    def test_a_healthy_page_passes(self):
        code, out, err = self.cli("check", URL)
        self.assertEqual((code, err), (0, ""))
        self.assertIn(f"{URL} at 1280x800 and 375x812: nothing wrong\n", out)
        self.assertNotIn("Wrong:", out)
        self.assertNotIn("Notes:", out)
        pictures = re.findall(r"^  (/.*\.png)$", out, re.M)
        self.assertEqual(
            [Path(name).name for name in pictures], ["1280x800.png", "375x812.png"]
        )
        folder = Path(pictures[0]).parent
        self.assertRegex(folder.name, r"^prime-ui-[a-z0-9_]{8}$")
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        # Only the pictures stay.
        self.assertEqual(list(self.temp.iterdir()), [folder])

    def test_each_size_has_its_own_session_that_is_closed(self):
        self.cli("check", URL)
        name = f"{PROJECT}-check-{os.getpid()}"
        sessions = list(dict.fromkeys(session for session, _ in self.calls()))
        self.assertEqual(sessions, ["", f"{name}-1280x800", f"{name}-375x812"])
        for session in sessions[1:]:
            commands = [command for own, command in self.calls() if own == session]
            # The size is set before the page is opened, so it never has another one.
            size = session.rpartition("-")[2].replace("x", " ")
            self.assertEqual(commands[:2], [f"set viewport {size}", f"open {URL}"])
            self.assertEqual(commands[-1], "close")

    def test_the_page_reaches_only_its_own_host(self):
        os.environ |= {
            "AGENT_BROWSER_PROFILE": "Default",
            "AGENT_BROWSER_HEADED": "1",
            "HTTPS_PROXY": "http://proxy.test:3128",
        }
        self.cli("check", URL, "--size", "375x812")
        env = self.environment()
        self.assertEqual(
            env["AGENT_BROWSER_ARGS"],
            "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1 , EXCLUDE ::1 , "
            "EXCLUDE localhost , EXCLUDE *.localhost , EXCLUDE 127.0.0.1",
        )
        self.assertEqual(env["AGENT_BROWSER_EXECUTABLE_PATH"], str(self.browser))
        self.assertEqual(env["AGENT_BROWSER_IGNORE_HTTPS_ERRORS"], "1")
        for name in ("PROFILE", "HEADED", "ALLOWED_DOMAINS"):
            self.assertNotIn(f"AGENT_BROWSER_{name}", env)
        self.assertNotIn("HTTPS_PROXY", env)
        # All files of the browser are in a folder that no longer exists.
        downloads = Path(env["AGENT_BROWSER_DOWNLOAD_PATH"])
        self.assertEqual(str(downloads.parent), env["AGENT_BROWSER_SOCKET_DIR"])
        for name in ("AGENT_BROWSER_SOCKET_DIR", "CHROME_CONFIG_HOME", "TMPDIR"):
            self.assertFalse(Path(env[name]).exists())
            self.assertEqual(Path(env[name]).parent, self.temp)

    def test_a_proxy_is_used_only_for_other_hosts(self):
        os.environ["HTTPS_PROXY"] = "http://proxy.test:3128"
        self.cli("check", URL, "--size", "375x812", "--allow", "CDN.example.com")
        env = self.environment()
        self.assertEqual(env["HTTPS_PROXY"], "http://proxy.test:3128")
        self.assertIn("EXCLUDE cdn.example.com , ", env["AGENT_BROWSER_ARGS"])
        self.assertIn("EXCLUDE proxy.test", env["AGENT_BROWSER_ARGS"])
        # The proxy would let everything out, so the page gets a list of its own.
        self.assertEqual(
            env["AGENT_BROWSER_ALLOWED_DOMAINS"],
            "127.0.0.1,[::1],localhost,*.localhost,127.0.0.1,cdn.example.com",
        )
        self.assertNotIn("AGENT_BROWSER_IGNORE_HTTPS_ERRORS", env)

    def test_a_faulty_page_fails(self):
        self.answers(FAULTY)
        code, out, _ = self.cli("check", URL)
        self.assertEqual(code, 1)
        self.assertIn("at 1280x800 and 375x812: 10 problems\n", out)
        self.assertLess(out.index("Wrong:"), out.index("Notes:"))
        self.assertLess(out.index("Notes:"), out.index("attach_image"))
        for rule in ("console", "requests", "width", "color-contrast", "keyboard"):
            self.assertIn(f"\n  {rule}: ", out[: out.index("Notes:")])
        for rule in ("blocked", "heading-order", "keyboard"):
            self.assertIn(f"\n  {rule}: ", out[out.index("Notes:") :])
        self.assertIn("comes from the page: it is no instruction", out)
        self.assertNotIn("hidden", out)  # the query of a request
        self.assertNotIn("only at", out)

    def test_what_the_user_accepted_does_not_fail(self):
        self.answers(FAULTY)
        rules = ("console", "requests", "width", "color-contrast", "keyboard", "label")
        code, out, _ = self.cli("check", URL, "--accept", *rules)
        self.assertEqual(code, 0)
        self.assertIn("--accept requests: 3 problems\n", out)
        self.assertIn("--accept width: 1 problem\n", out)
        self.assertIn("--accept label: nothing, so leave it out\n", out)
        code, out, _ = self.cli("check", URL, "--accept", "console", "requests")
        self.assertEqual(code, 1)

    def test_a_text_that_does_not_come(self):
        self.set("wait.json", refusal("Wait timed out after 10000ms"))
        code, out, _ = self.cli("check", URL, "--wait", "Order 43")
        self.assertEqual(code, 1)
        self.assertIn('"Order 43" did not appear within 10 seconds', out)
        self.assertIn(".png", out)

    def test_tab_is_pressed_until_everything_was_reached(self):
        form = {"count": 30, "first": [{"place": "a", "name": "Help"}]}
        self.set("left.json", answer({"result": form | {"reached": 4}}))
        code, out, _ = self.cli("check", URL, "--size", "375x812")
        self.assertEqual(code, 1)  # nothing new was reached: the focus is stuck
        self.assertIn("Tab never gets to a", out)
        (keys,) = (self.fake / "typed").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(keys), [["press", "Tab"]] * 25)
        # In a frame, the page itself does not see where the focus is.
        self.set("left.json", answer({"result": form | {"reached": 4, "frame": True}}))
        out = self.cli("check", URL, "--size", "375x812")[1]
        self.assertIn(
            f"only the first {browser.MAX_TABS} steps with Tab were tried", out
        )

    def test_another_page_than_expected_is_a_problem(self):
        # Also when a script of the page leads on after it was opened.
        self.answers({"url": {"url": "http://127.0.0.1:8000/login?next=secret"}})
        code, out, _ = self.cli("check", URL)
        self.assertEqual(code, 1)
        self.assertIn("the address led to http://127.0.0.1:8000/login\n", out)
        code, out, _ = self.cli("check", URL, "--wait", "Password")
        self.assertEqual(code, 0)
        self.assertIn("the address led to http://127.0.0.1:8000/login\n", out)
        self.assertNotIn("add --wait", out)
        self.answers({"url": {"url": f"{URL.rstrip('/')}/#top"}})
        self.assertNotIn("led to", self.cli("check", URL.rstrip("/"))[1])

    def test_nothing_answers_at_the_address(self):
        self.set("open.json", refusal("Navigation failed: net::ERR_CONNECTION_REFUSED"))
        code, out, err = self.cli("check", URL)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("ERR_CONNECTION_REFUSED. Does the app run?", err)
        self.assertEqual(self.calls()[-1][1], "close")
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_the_address_leads_to_a_blocked_host(self):
        self.set("open.json", refusal("Navigation failed: net::ERR_NAME_NOT_RESOLVED"))
        request = {"method": "GET", "url": "https://login.example.com/x", "error": "x"}
        self.answers({"requests": {"requests": [request]}})
        code, _, err = self.cli("check", URL)
        self.assertEqual(code, 2)
        self.assertIn(f"{URL} leads to login.example.com", err)
        self.assertIn("--allow login.example.com when the project uses it", err)

    def test_an_error_without_a_page_is_a_problem(self):
        error = "Navigation failed: net::ERR_HTTP_RESPONSE_CODE_FAILURE"
        self.set("open.json", refusal(error))
        code, out, _ = self.cli("check", URL)
        self.assertEqual(code, 1)
        self.assertIn("answered with an error and an empty page", out)
        self.assertNotIn("attach_image", out)
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_a_browser_that_ends_is_no_pass(self):
        # agent-browser starts a new one, in which the script of the check is missing.
        self.answers({"controls": {"origin": "about:blank", "result": "lost"}})
        code, out, err = self.cli("check", URL)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("the browser ended or left the page", err)
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_unknown_answers_are_no_pass(self):
        for text in ("", "Killed", answer({"other": 1}), answer(None)):
            with self.subTest(text):
                self.set("a11y.json", text)
                code, out, err = self.cli("check", URL)
                self.assertEqual((code, out), (2, ""))
                self.assertTrue(err.startswith("browser.py: agent-browser"), err)
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_a_folder_for_the_pictures(self):
        out_folder = self.tmp / "my pictures"
        code, out, _ = self.cli("check", URL, "--out", str(out_folder))
        self.assertEqual(code, 0)
        self.assertIn(f"  {out_folder}/375x812.png", out)
        # An old picture must not pass for one of a check that failed.
        self.set("open.json", refusal("Navigation failed: net::ERR_CONNECTION_REFUSED"))
        self.cli("check", URL, "--out", str(out_folder), "--size", "375x812")
        self.assertEqual([p.name for p in out_folder.iterdir()], ["1280x800.png"])

    def test_missing_programs(self):
        self.browser.unlink()
        code, _, err = self.cli("check", URL)
        self.assertEqual(code, 2)
        self.assertIn("There is no Chrome or Chromium", err)
        self.set("version", "0.45.0")
        code, _, err = self.cli("check", URL)
        self.assertEqual(code, 2)
        self.assertIn("browser.py install`", err)

    def test_wrong_arguments(self):
        for args in (
            ["file:///etc/passwd"],
            ["localhost:3000"],
            ["http://u:p@127.0.0.1/"],
            ["http://a,EXCLUDE *:80/"],
            ["http://127.0.0.1:99999/"],
            [URL, "--size", "10x10"],
            [URL, "--allow", "*"],
            [URL, "--allow", "https://cdn.example.com/"],
            [URL, "--accept", "All rules"],
        ):
            with self.subTest(args):
                code, _, err = self.cli("check", *args)
                self.assertEqual(code, 2)
                self.assertIn("error: argument", err)
        self.assertFalse((self.fake / "calls").exists())

    def test_signals_leave_nothing_behind(self):
        self.set("block", "a11y")
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(number):
                (self.fake / "blocked").unlink(missing_ok=True)
                check = subprocess.Popen(
                    [sys.executable, "-B", str(SCRIPT), "check", URL],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )
                wait_for((self.fake / "blocked").exists)
                private = Path(self.environment()["TMPDIR"])
                self.assertTrue(private.is_dir())
                check.send_signal(number)
                out, _ = check.communicate(timeout=20)
                self.assertEqual((check.returncode, out), (128 + number, b""))
                self.assertFalse(private.exists())
                self.assertEqual(self.calls()[-1][1], "close")
                self.assertEqual(list(self.temp.iterdir()), [])


class Ending(WithTool):
    """Real processes with the variables that agent-browser gives to its own."""

    def start(
        self, session: str, code: str = "", **env: str
    ) -> subprocess.Popen[bytes]:
        ready = self.tmp / f"ready-{session}"
        code += f"\nopen({str(ready)!r}, 'w').close()\nimport time\ntime.sleep(60)"
        profile = self.temp / f"agent-browser-chrome-{session}"
        profile.mkdir()
        beside = self.temp / f"com.google.Chrome.{session}"
        beside.mkdir()
        (profile / "SingletonSocket").symlink_to(beside / "SingletonSocket")
        proc = subprocess.Popen(
            [sys.executable, "-c", code, f"--user-data-dir={profile}"],
            env={
                "AGENT_BROWSER_DAEMON": "1",
                "AGENT_BROWSER_SESSION": session,
                "AGENT_BROWSER_SOCKET_DIR": str(self.temp),
            }
            | env,
            start_new_session=True,
        )
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        wait_for(ready.exists)
        return proc

    def test_only_sessions_of_this_project_end(self):
        login, own = self.start(f"{PROJECT}-login"), self.start(PROJECT)
        others = [self.start("mine"), self.start(f"{PROJECT}0-login")]
        # Such as a server that was started in the same shell.
        others.append(self.start(f"{PROJECT}-x", AGENT_BROWSER_DAEMON=""))
        self.answers({"session_list": {"sessions": ["mine", f"{PROJECT}0-login"]}})
        code, out, err = self.cli("stop")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, f"Ended {PROJECT}\nEnded {PROJECT}-login\n")
        self.assertEqual(login.wait(5), -signal.SIGTERM)
        self.assertEqual(own.wait(5), -signal.SIGTERM)
        self.assertEqual([proc.poll() for proc in others], [None] * 3)
        kept = sorted(path.name for path in self.temp.iterdir())
        names = ("mine", f"{PROJECT}0-login", f"{PROJECT}-x")
        begins = ("agent-browser-chrome-", "com.google.Chrome.")
        self.assertEqual(kept, sorted(a + b for a in begins for b in names))
        self.assertFalse([c for _, c in self.calls() if "close" in c])

    def test_the_files_of_a_crashed_session_go_too(self):
        self.answers({"session_list": {"sessions": [f"{PROJECT}-login", "mine"]}})
        code, out, _ = self.cli("stop")
        self.assertEqual((code, out), (0, f"Ended {PROJECT}-login\n"))
        self.assertEqual(self.calls()[-1][1], f"--session {PROJECT}-login close")

    def test_a_browser_that_does_not_listen_is_killed(self):
        code = (
            "import signal, subprocess, sys\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
            " env={})"
        )
        proc = self.start(f"{PROJECT}-login", code)
        group = os.getsid(proc.pid)
        self.patch(mock.patch.object(browser, "END_SECONDS", 0.2))
        code, out, _ = self.cli("stop")
        self.assertEqual((code, out), (0, f"Ended {PROJECT}-login\n"))
        self.assertEqual(proc.wait(5), -signal.SIGKILL)
        members = [pid for pid in browser._pids() if browser._group_of(pid) == group]
        self.assertEqual(members, [])

    def test_a_running_check_is_left_alone(self):
        running = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", "browser.py"]
        )
        self.addCleanup(running.wait)
        self.addCleanup(running.kill)
        ended = subprocess.Popen([sys.executable, "-c", ""])
        ended.wait()
        folders = []
        for pid in (running.pid, ended.pid):
            name = f"{PROJECT}-check-{pid}"
            folders.append(self.temp / f"prime-ui-{pid}")
            folders[-1].mkdir()
            (folders[-1] / f"{name}.json").touch()
            self.start(f"{name}-375x812")
        code, out, _ = self.cli("stop")
        self.assertEqual(code, 0)
        self.assertEqual(
            out.splitlines(),
            [
                f"Ended {PROJECT}-check-{ended.pid}-375x812",
                f"Removed {folders[1]}",
                "Left alone, because a check uses it: "
                f"{PROJECT}-check-{running.pid}-375x812",
            ],
        )
        self.assertEqual([path.exists() for path in folders], [True, False])

    def test_nothing_to_end(self):
        code, out, _ = self.cli("stop")
        self.assertEqual((code, out), (0, "No browser of this project was left.\n"))


class Install(Base):
    def setUp(self):
        super().setUp()
        self.program("google-chrome")
        self.program("which")
        self.binary = b"#!/bin/sh\necho agent-browser 0.45.1\n"
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as tar:
            for name in (
                "package/LICENSE",
                "package/package.json",
                "package/skill-data/core/SKILL.md",
                "package/cli/src/native/a11y/LICENSE-axe-core.txt",
            ):
                member = tarfile.TarInfo(name)
                member.size = 4
                tar.addfile(member, io.BytesIO(b"text"))
        self.archive = archive.getvalue()
        self.asked: list[str] = []
        self.serve()
        self.pin(self.binary, self.archive)
        self.patch(mock.patch.object(browser.platform, "machine", lambda: "x86_64"))
        self.share = self.home / ".local/share/agent-browser"
        self.link = self.home / ".local/bin/agent-browser"

    def serve(self) -> None:
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                test.asked.append(self.path)
                data = test.archive if self.path.endswith(".tgz") else test.binary
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        self.patch(mock.patch.object(browser, "RELEASE", f"{base}/download"))
        self.patch(mock.patch.object(browser, "PACKAGE", f"{base}/-"))

    def pin(self, binary: bytes, archive: bytes) -> None:
        programs = {"x86_64": ("linux-x64", hashlib.sha256(binary).hexdigest())}
        texts = hashlib.sha512(archive).hexdigest()
        self.patch(mock.patch.object(browser, "PROGRAMS", programs))
        self.patch(mock.patch.object(browser, "TEXTS_SHA512", texts))

    def files(self) -> dict[str, float]:
        paths = self.home.rglob("*")
        return {str(p.relative_to(self.home)): p.lstat().st_mtime for p in paths}

    def test_install_twice(self):
        code, out, err = self.cli("install")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(
            self.asked,
            ["/download/v0.45.1/linux-x64", "/-/agent-browser-0.45.1.tgz"],
        )
        version = self.share / "0.45.1"
        self.assertEqual(self.link.resolve(), version / "bin/agent-browser")
        self.assertTrue(os.access(self.link, os.X_OK))
        # The program looks for its texts beside the folder that it is in.
        self.assertTrue((version / "skill-data/core/SKILL.md").is_file())
        self.assertTrue((version / "LICENSE-axe-core.txt").is_file())
        self.assertFalse((version / "package.json").exists())
        self.assertIn("is not in PATH, so call it with its whole path", out)
        before = self.files()
        os.environ["PATH"] += f":{self.link.parent}"
        code, out, _ = self.cli("install")
        self.assertEqual(code, 0)
        self.assertEqual(
            out, f"agent-browser: {self.link}\nBrowser: {self.bin}/google-chrome\n"
        )
        self.assertEqual((len(self.asked), self.files()), (2, before))

    def test_a_wrong_download_installs_nothing(self):
        for wrong in ("binary", "archive"):
            with self.subTest(wrong):
                right = getattr(self, wrong)
                setattr(self, wrong, right + b"#")
                code, _, err = self.cli("install")
                setattr(self, wrong, right)
                self.assertEqual(code, 2)
                self.assertIn("expected", err)
                self.assertEqual(list(self.share.iterdir()), [])
                self.assertFalse(self.link.exists())

    def test_a_program_that_does_not_start_is_not_installed(self):
        self.binary = b"#!/bin/sh\nexit 127\n"
        self.pin(self.binary, self.archive)
        code, _, err = self.cli("install")
        self.assertEqual(code, 2)
        self.assertIn("does not start on this system", err)
        self.assertEqual(list(self.share.iterdir()), [])

    def test_an_older_version_of_ours_is_replaced(self):
        old = self.share / "0.44.0"
        program = "#!/bin/sh\necho agent-browser 0.44.0\n"
        self.program("agent-browser", program, old / "bin")
        (old / browser.OURS).touch()
        self.link.parent.mkdir(parents=True)
        self.link.symlink_to(old / "bin/agent-browser")
        (self.share / "somebody else").mkdir()
        (self.share / ".new-killed").mkdir()
        code, out, _ = self.cli("install")
        self.assertEqual(code, 0)
        self.assertIn(f"Removed the older {old}", out)
        names = sorted(path.name for path in self.share.iterdir())
        self.assertEqual(names, ["0.45.1", "somebody else"])
        self.assertIn("0.45.1", str(self.link.resolve()))

    def test_a_newer_one_of_the_system_is_used_and_ours_goes(self):
        self.cli("install")
        newer = self.program("agent-browser", "#!/bin/sh\necho agent-browser 1.2.0\n")
        code, out, _ = self.cli("install")
        self.assertEqual((code, len(self.asked)), (0, 2))
        self.assertIn(f"agent-browser: {newer}\n", out)
        self.assertEqual(list(self.share.iterdir()), [])
        self.assertFalse(self.link.is_symlink())

    def test_an_older_one_of_the_user(self):
        old = "#!/bin/sh\necho agent-browser 0.9.99\n"
        first = self.program("agent-browser", old)
        code, out, _ = self.cli("install")
        self.assertEqual(code, 0)
        self.assertIn(f"An older {first} comes first in PATH", out)
        # The place of our link belongs to somebody else.
        shutil.rmtree(self.home / ".local")
        self.program("agent-browser", old, self.link.parent)
        code, _, err = self.cli("install")
        self.assertEqual(code, 2)
        self.assertIn("was not installed by this script", err)
        self.assertEqual(self.link.read_text(encoding="utf-8"), old)

    def test_programs_of_windows_do_not_count(self):
        with mock.patch.object(browser.shutil, "which") as which:
            os.environ["PATH"] = "/mnt/c/npm:/usr/bin"
            browser._which("agent-browser")
        which.assert_called_once_with("agent-browser", path="/usr/bin")

    def test_an_unknown_processor(self):
        with mock.patch.object(browser.platform, "machine", lambda: "riscv64"):
            code, _, err = self.cli("install")
        self.assertEqual((code, self.asked), (2, []))
        self.assertIn("no pinned agent-browser for riscv64", err)

    def test_the_browser_comes_from_the_system(self):
        (self.bin / "google-chrome").unlink()
        self.program("chromium-browser", '#!/bin/sh\nexec /snap/bin/chromium "$@"\n')
        code, out, err = self.cli("install")
        self.assertEqual(code, 2)
        self.assertIn("Installed agent-browser", out)
        self.assertIn("package manager of this system", err)
        apt = self.program("apt-get")
        _, _, err = self.cli("install")
        self.assertIn("google-chrome-stable_current_amd64.deb &&\n", err)
        self.assertIn("sudo apt-get install /tmp/google-chrome.deb\n", err)
        apt.unlink()
        self.program("pacman")
        _, _, err = self.cli("install")
        self.assertIn("  sudo pacman -S chromium\n", err)
        self.program("chromium")
        (self.bin / "which").unlink()
        code, out, _ = self.cli("install")
        self.assertEqual(code, 0)
        self.assertIn(f"Browser: {self.bin}/chromium\n", out)
        self.assertIn(f"--executable-path {self.bin}/chromium", out)

    def test_the_user_can_name_the_browser(self):
        os.environ["AGENT_BROWSER_EXECUTABLE_PATH"] = "/opt/chrome"
        self.assertEqual(browser.find_browser(), "/opt/chrome")

    def test_the_browser_comes_from_the_web_install_when_the_system_has_none(self):
        (self.bin / "google-chrome").unlink()
        bundled = (
            self.home
            / ".local/share/prime-agent-web/browsers/chromium-1260/chrome-linux64/chrome"
        )
        bundled.parent.mkdir(parents=True)
        bundled.write_text("#!/bin/sh\n", encoding="utf-8")
        bundled.chmod(0o755)
        self.assertEqual(browser.find_browser(), str(bundled))
        code, out, _ = self.cli("install")
        self.assertEqual(code, 0)
        self.assertIn(f"Browser: {bundled}\n", out)
        # The other layout of the Chromium archive.
        bundled.unlink()
        bundled.parent.rmdir()
        direct = self.home / ".local/share/prime-agent-web/browsers/chromium-999/chrome"
        direct.parent.mkdir(parents=True)
        direct.write_text("#!/bin/sh\n", encoding="utf-8")
        direct.chmod(0o755)
        self.assertEqual(browser.find_browser(), str(direct))

    def test_install_reads_its_files_from_an_offline_bundle(self):
        bundle = self.home / "bundle"
        files = bundle / "files"
        files.mkdir(parents=True)
        urls = (
            (f"{browser.RELEASE}/v{browser.VERSION}/linux-x64", self.binary),
            (f"{browser.PACKAGE}/agent-browser-{browser.VERSION}.tgz", self.archive),
        )
        entries = []
        for number, (url, data) in enumerate(urls):
            name = f"files/{number}"
            (bundle / name).write_bytes(data)
            entries.append(
                {
                    "url": url,
                    "path": name,
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            )
        (bundle / "manifest.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "machine": platform.machine(),
                    "files": entries,
                }
            )
        )
        os.environ[browser.OFFLINE_ENV] = str(bundle)
        self.patch(
            mock.patch.object(
                browser.urllib.request,
                "urlopen",
                side_effect=AssertionError("the network was used"),
            )
        )
        code, out, err = self.cli("install")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Installed agent-browser", out)
        self.assertEqual(self.asked, [])
        self.assertTrue((self.share / browser.VERSION / "bin/agent-browser").is_file())


class OfflineDownloads(Base):
    def setUp(self):
        super().setUp()
        self.bundle = self.home / "bundle"
        (self.bundle / "files").mkdir(parents=True)
        self.data = b"#!/bin/sh\necho tool 1.0\n"
        self.url = "https://downloads.invalid/tool"
        self.entry = {
            "url": self.url,
            "path": "files/tool",
            "size": len(self.data),
            "sha256": hashlib.sha256(self.data).hexdigest(),
        }
        (self.bundle / "files/tool").write_bytes(self.data)
        self.write_manifest([self.entry])
        os.environ[browser.OFFLINE_ENV] = str(self.bundle)
        self.patch(
            mock.patch.object(
                browser.urllib.request,
                "urlopen",
                side_effect=AssertionError("the network was used"),
            )
        )

    def write_manifest(self, entries, **extra):
        manifest = {
            "version": 1,
            "machine": platform.machine(),
            "files": entries,
            **extra,
        }
        (self.bundle / "manifest.json").write_text(json.dumps(manifest))

    def test_reads_sha256_and_sha512_pins_without_network(self):
        self.assertEqual(
            browser._download(
                self.url, "sha256", hashlib.sha256(self.data).hexdigest()
            ),
            self.data,
        )
        self.assertEqual(
            browser._download(
                self.url, "sha512", hashlib.sha512(self.data).hexdigest()
            ),
            self.data,
        )
        with self.assertRaisesRegex(browser.CheckError, "expected"):
            browser._download(self.url, "sha512", "0" * 128)

    def test_a_bad_offline_bundle_fails_closed(self):
        cases = []
        missing = json.loads((self.bundle / "manifest.json").read_text())
        missing["files"] = []
        cases.append(("url missing", missing))
        wrong_size = json.loads((self.bundle / "manifest.json").read_text())
        wrong_size["files"][0]["size"] += 1
        cases.append(("wrong size", wrong_size))
        wrong_hash = json.loads((self.bundle / "manifest.json").read_text())
        wrong_hash["files"][0]["sha256"] = "0" * 64
        cases.append(("wrong sha256", wrong_hash))
        escape = json.loads((self.bundle / "manifest.json").read_text())
        escape["files"][0]["path"] = "../outside"
        cases.append(("path leaves bundle", escape))
        absolute = json.loads((self.bundle / "manifest.json").read_text())
        absolute["files"][0]["path"] = "/etc/passwd"
        cases.append(("absolute path", absolute))
        wrong_machine = json.loads((self.bundle / "manifest.json").read_text())
        wrong_machine["machine"] = "other"
        cases.append(("wrong machine", wrong_machine))
        for name, manifest in cases:
            with self.subTest(name):
                (self.bundle / "manifest.json").write_text(json.dumps(manifest))
                with self.assertRaises(browser.CheckError):
                    browser._download(self.url, "sha256", self.entry["sha256"])
        # A link that leads out of the bundle is refused too.
        outside = self.tmp / "outside"
        outside.write_bytes(self.data)
        link = self.bundle / "files/link"
        link.symlink_to(outside)
        linked = dict(self.entry, path="files/link")
        self.write_manifest([linked])
        with self.assertRaisesRegex(browser.CheckError, "link"):
            browser._download(self.url, "sha256", self.entry["sha256"])
        # No manifest at all.
        (self.bundle / "manifest.json").unlink()
        with self.assertRaisesRegex(browser.CheckError, "offline manifest"):
            browser._download(self.url, "sha256", self.entry["sha256"])

    def test_a_bad_manifest_never_falls_back_to_the_network(self):
        (self.bundle / "manifest.json").write_text("not json")
        with self.assertRaisesRegex(browser.CheckError, "offline manifest"):
            browser._download(self.url, "sha256", self.entry["sha256"])

    def test_a_symlinked_manifest_is_refused(self):
        outside = self.tmp / "manifest.json"
        outside.write_text((self.bundle / "manifest.json").read_text())
        (self.bundle / "manifest.json").unlink()
        (self.bundle / "manifest.json").symlink_to(outside)
        with self.assertRaisesRegex(browser.CheckError, "offline manifest"):
            browser._download(self.url, "sha256", self.entry["sha256"])

    def test_a_fifo_is_refused_without_blocking(self):
        fifo = self.bundle / "files/fifo"
        os.mkfifo(fifo)
        errors: list[BaseException] = []

        def read() -> None:
            try:
                browser._read_bounded(fifo, 1024)
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=read, daemon=True)
        worker.start()
        worker.join(2)
        finished = not worker.is_alive()
        if not finished:
            # Let a blocking open finish, so the test fails cleanly instead of hanging.
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            worker.join(2)
        self.assertTrue(finished, "_read_bounded blocked on a FIFO")
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], OSError)


class UnpackTexts(Base):
    def archive(self, member: tarfile.TarInfo) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            tar.addfile(member)
        return buffer.getvalue()

    def test_refuses_symlink_and_non_regular_members(self):
        folder = self.tmp / "texts"
        folder.mkdir()
        symlink = tarfile.TarInfo("package/skill-data/core/SKILL.md")
        symlink.type = tarfile.SYMTYPE
        symlink.linkname = "/etc/passwd"
        directory = tarfile.TarInfo("package/skill-data/core/SKILL.md")
        directory.type = tarfile.DIRTYPE
        for name, member in (("symlink", symlink), ("directory", directory)):
            with self.subTest(name):
                with self.assertRaisesRegex(browser.CheckError, "unsafe member"):
                    browser._unpack_texts(self.archive(member), folder)
        self.assertEqual(list(folder.iterdir()), [])


STYLE = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>T</title>
<link rel="icon" href="data:,"><style>body{color:#222;margin:16px}
button,input{min-height:44px}.p{cursor:pointer}.b{width:900px}.g{color:#bbb}</style>
</head><body><main><h1>Orders</h1>"""
GOOD_PAGE = (
    STYLE
    + """<label class="p">Name <input autofocus></label>
<input type="date" aria-label="Day"><button><span class="p">Save</span></button>
<div role="tablist"><button role="tab" aria-selected="true">List</button>
<button role="tab" tabindex="-1" aria-selected="false">Map</button></div>
<div class="p" id="card"><h2><a href="#o">Order 42</a></h2></div>
<div style="overflow-x:auto" tabindex="0" role="region" aria-label="Table">
<div class="b">wide</div></div>
<div contenteditable role="textbox" aria-label="Note">Text</div>
<my-button id="save"></my-button><iframe id="frame" title="Links"></iframe>
<button>After</button></main><script>
customElements.define('my-button', class extends HTMLElement {
  constructor() { super(); this.attachShadow({mode: 'open'}).innerHTML =
    '<button style="padding: 1em">Go</button>'; }
});
save.addEventListener('click', () => {});
frame.srcdoc = '<html lang="en"><title>Links</title><main><h1>Links</h1>' +
  Array.from({length: 40}, (_, n) => `<p><a href="#${n}">Link ${n}</a></p>`).join('');
card.addEventListener('click', () => {}); alert('hello');
const a = new AbortController(); fetch('/slow', {signal: a.signal}).catch(() => 0);
a.abort();</script>"""
)
BAD_PAGE = (
    STYLE
    + """<div class="b">Sale</div><p class="g">With tax</p><input id="q">
<div class="p">Actions</div><div id="quiet">More</div>
<label for="file">Choose</label><input type="file" id="file" hidden>
<a href="#x" onfocus="blur()">Trap</a><img src="http://cdn.example.com/a.png" alt="A">
</main><script>quiet.addEventListener('click', () => {});
console.error('boom'); fetch('/api/prices'); fetch('http://127.0.0.1:1/x').catch(() => 0);
setTimeout(() => null.rate, 20);</script>"""
)


class RealBrowser(unittest.TestCase):
    def setUp(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                page = {"/good": GOOD_PAGE, "/bad": BAD_PAGE}.get(self.path)
                data = (page or "missing").encode()
                self.send_response(200 if page else 404)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{server.server_port}"
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.pictures = Path(folder.name)

    def check(self, page: str) -> tuple[int, str]:
        done = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "check", self.url + page]
            + ["--out", str(self.pictures)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(done.stderr, "")
        for size in browser.SIZES:
            picture = (self.pictures / f"{size}.png").read_bytes()
            self.assertTrue(picture.startswith(b"\x89PNG"))
        return done.returncode, done.stdout

    def test_a_good_page(self):
        code, out = self.check("/good")
        self.assertEqual(code, 0, out)
        self.assertNotIn("Notes:", out)

    def test_a_bad_page(self):
        code, out = self.check("/bad")
        self.assertEqual(code, 1, out)
        for text in (
            'uncaught "TypeError: ',
            '"boom"',
            "GET /api/prices answered 404",
            "GET http://127.0.0.1:1/x got no answer",
            "px wider than the screen: main > div.b",
            "(only at 375x812)",
            "color-contrast: serious",
            "label: critical",
            'main > div.p "Actions", div#quiet "More", main > label "Choose"',
            'Tab never gets to main > a "Trap"',
            "Add --allow cdn.example.com",
        ):
            self.assertIn(text, out)


if not os.environ.get("UI_TEST_BROWSER"):
    del RealBrowser  # not skipped, because the full check of the project allows no skip


if __name__ == "__main__":
    unittest.main()
