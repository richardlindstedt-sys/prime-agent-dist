"""Tests for terminal.py with the tmux of the system and small programs."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock
from xml.etree import ElementTree

SKILL_DIR = Path(__file__).resolve().parent
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))

import terminal  # noqa: E402

SCRIPT = SKILL_DIR / "terminal.py"
MENU = """
import curses

ITEMS = ["New file", "Open file", "Save", "Größe ändern", "日本語 menu", "Quit"]

def main(screen):
    curses.curs_set(1)
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_WHITE, curses.COLOR_BLUE)
    curses.set_escdelay(25)
    chosen, name = 0, ""
    while True:
        rows, columns = screen.getmaxyx()
        screen.erase()
        screen.addnstr(0, 0, " Demo menu ", columns - 1, curses.color_pair(1))
        for number, item in enumerate(ITEMS):
            if 2 + number < rows:
                look = curses.A_REVERSE if number == chosen else 0
                screen.addnstr(2 + number, 2, f"{item:<20}", columns - 3, look)
        if rows > 9:
            screen.addnstr(9, 0, f"Name: {name}", columns - 1)
        key = screen.get_wch()
        if key == curses.KEY_DOWN:
            chosen = (chosen + 1) % len(ITEMS)
        elif key == "\\n":
            return chosen
        elif isinstance(key, str):
            name += key

raise SystemExit(curses.wrapper(main))
"""
# It shows the bytes that it gets, after a first line that can switch something on.
BYTES = """
import os, sys, tty
tty.setraw(0)
print(sys.argv[1].encode().decode("unicode_escape") + "ready", end="\\r\\n", flush=True)
got = b""
while not got.endswith(b"q"):
    got += os.read(0, 1000)
    print("\\x1b[2;1H" + got.hex(), end="", flush=True)
"""
STUBBORN = """
import os, signal, time
for number in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
    signal.signal(number, signal.SIG_IGN)
if os.fork() == 0:
    os.setsid()
print("up", flush=True)
while True:
    time.sleep(60)
"""
# Its answer to a key: "n" a new result, "s" the same one again, "c" the same one after
# the screen was empty.
RESULT = """
import sys, time, tty
tty.setcbreak(0)
number = 0
while True:
    print(f"\\x1b[H\\x1b[JRESULT {number}", end="", flush=True)
    key = sys.stdin.read(1)
    number += key == "n"
    print("\\x1b[H\\x1b[Jloading" if key == "c" else "", end="", flush=True)
    time.sleep(0.2)
"""
COUNT = """
import os, sys, tty
tty.setraw(0)
print("ready", end="\\r\\n", flush=True)
got = b""
while not got.endswith(b"\\x04"):
    got += os.read(0, 65536)
print("got", len(got) - 1, "same", got[:-1] == 5000 * "Größe 日本;\\tx\\n".encode())
"""
PASSWORD = """
import getpass
secret = getpass.getpass("Code: ")
print("length", len(secret), "end", secret[-1:], input("Sure? "))
"""


SLEEP = ("--", "sh", "-c", "echo up; exec sleep 60")
IGNORES_HUP = ("--", "sh", "-c", "trap '' HUP; echo up; sleep 60; echo down")


class TerminalTests(unittest.TestCase):
    def setUp(self):
        # Not in TMPDIR: the path of a socket cannot be longer than about 100 bytes.
        temp = tempfile.TemporaryDirectory(prefix="pa-", dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home, self.bin = self.base / "home", self.base / "bin"
        self.project = self.home / "shop"
        for path in (self.project / ".git", self.bin):
            path.mkdir(parents=True)
        # Only these: a computer can have a program that makes pictures, or not.
        for name in ("tmux", "sh", "env", "sleep", "setsid"):
            found = shutil.which(name)
            assert found, f"{name} is missing: install its package of the system"
            (self.bin / name).symlink_to(found)
        # As in Prime Agent, which has no terminal and switches colors off.
        self.env = {
            "HOME": str(self.home),
            "PATH": str(self.bin),
            "TMUX_TMPDIR": str(self.base),
            "LANG": "C",
            "TERM": "dumb",
            "NO_COLOR": "1",
            "CLICOLOR": "0",
            "FORCE_COLOR": "0",
            "COLUMNS": "33",
        }
        self.addCleanup(self.stop_everything)

    def stop_everything(self):
        self.run_script("stop", "--everywhere")
        limit = time.monotonic() + 5
        while (left := self.processes()) and time.monotonic() < limit:
            time.sleep(0.02)
        for pid in left:
            os.kill(pid, signal.SIGKILL)
        self.assertEqual(left, {}, "these processes were still there")

    def processes(self):
        """Everything that was started with the environment of this test."""
        mark, found = f"TMUX_TMPDIR={self.base}".encode(), {}
        for entry in Path("/proc").iterdir():
            try:
                if mark in (entry / "environ").read_bytes().split(b"\0"):
                    text = (entry / "cmdline").read_bytes().replace(b"\0", b" ")
                    found[int(entry.name)] = text.decode()
            except (OSError, ValueError):
                continue
        return found

    def run_script(self, *args, cwd=None, stdin=""):
        """Run it in this process, because a new Python for each call takes long."""
        out, err = io.StringIO(), io.StringIO()
        given = io.TextIOWrapper(io.BytesIO(stdin.encode()))
        with (
            contextlib.chdir(cwd or self.project),
            mock.patch.dict(os.environ, self.env, clear=True),
            mock.patch.object(sys, "stdin", given),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            try:
                code = terminal.main([*args])
            except SystemExit as exc:  # from argparse
                code = exc.code
        return subprocess.CompletedProcess(args, code, out.getvalue(), err.getvalue())

    def out(self, *args, code=0, **options):
        done = self.run_script(*args, **options)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout

    def refused(self, *args, code=1, **options):
        done = self.run_script(*args, **options)
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stderr

    def python(self, text, *args):
        """The command line of a small program."""
        path = self.base / "program.py"
        path.write_text(textwrap.dedent(text), encoding="utf-8")
        return ("--", sys.executable, "-B", str(path), *args)

    def test_a_menu_is_used_with_text_and_keys(self):
        out = self.out(
            "start", "app", "--for", "Name:", "--size", "60x15", *self.python(MENU)
        )
        self.assertIn("[app: running; 60x15, cursor row 10 column 7; after ", out)
        self.assertIn("[marked rows: 1 blue 'Demo menu'; 3 reverse 'New file']", out)
        self.assertIn("\n  日本語 menu\n  Quit\n", out)
        out = self.out("send", "app", "--text", "Zoë 日本 -x a;", "Down", "Down")
        self.assertIn("\nName: Zoë 日本 -x a;\n[app: running;", out)
        self.assertIn("5 reverse 'Save'", out)
        out = self.out("send", "app", "Enter")
        self.assertIn("[app: ended with exit code 2; 60x15", out)
        self.assertEqual(self.out("stop", "app"), "app: ended with exit code 2\n")

    def test_a_program_does_not_see_that_it_was_started_by_an_agent(self):
        # As Prime Agent sets them, but the last two are from the user.
        self.env |= {"EDITOR": "true", "VISUAL": "true", "PAGER": "cat"}
        self.env |= {"GIT_PAGER": "cat", "GIT_SEQUENCE_EDITOR": "true"}
        self.env |= {"GIT_ASKPASS": "true", "DEBIAN_FRONTEND": "noninteractive"}
        self.env |= {"GIT_EDITOR": "vim", "OWN": "true"}
        gone = "NO_COLOR CLICOLOR FORCE_COLOR COLUMNS TMUX EDITOR VISUAL PAGER"
        gone += " GIT_PAGER GIT_SEQUENCE_EDITOR GIT_ASKPASS DEBIAN_FRONTEND"
        shown = "".join(f"${name}" for name in gone.split())
        program = f'echo "$TERM,{shown},$LC_ALL,$GIT_EDITOR,$OWN"'
        out = self.out("start", "app", "--", "sh", "-c", program)
        self.assertEqual(out.splitlines()[0], "tmux-256color,,C.UTF-8,vim,true")

    def screen(self, name, rows):
        """What `start` says below the screen for a program that prints these rows."""
        program = self.python(
            "import sys; print(sys.argv[1]); input()", "\n".join(rows)
        )
        out = self.out("start", name, "--size", "60x26", *program)
        self.out("stop", name)
        return out.partition("cursor row ")[2].partition("]\n")[2]

    def test_the_selected_row_is_named_in_a_window_that_is_painted_in_full(self):
        def row(number, codes, text="item"):
            return f"\x1b[{codes}m│ {text} {number}      │\x1b[0m"

        painted = [row(n, "30;47") for n in range(1, 21)]
        painted[17] = f"\x1b[30;47m│ \x1b[37;41mitem 18{' ' * 6}\x1b[30;47m│\x1b[0m"
        self.assertEqual(
            self.screen("box", painted), "[marked rows: 18 red 'item 18']\n"
        )
        # More rows outside of the window than in it.
        out = self.screen("half", [*map(str, range(14)), *painted[10:20]])
        self.assertIn("[marked rows: 22 red 'item 18'; white in 9 rows from 15", out)
        # Nothing is left out in silence.
        out = self.screen("many", [row(n, f"48;5;{n + 20}") for n in range(1, 12)])
        self.assertIn("; 8 color 28 '│ item 8  │'; and 3 more]\n", out)
        out = self.screen("long", ["", row(1, 7, "x" * 50)])
        self.assertEqual(out, f"[marked rows: 2 reverse '│ {'x' * 45}…']\n")

    def test_a_row_that_only_its_text_marks_is_named_as_uncertain(self):
        rows = [
            "Which one?",
            "  one",
            "\x1b[1;36m❯ two\x1b[0m",
            "  \x1b[4mthree\x1b[0m",
        ]
        self.assertEqual(
            self.screen("app", rows),
            "[other text: 3 bold cyan '❯ two'; 4 underline 'three']\n"
            "[no row is marked for certain: a picture shows what is selected]\n",
        )
        rows = ["Which one?", *(f"\x1b[2m  {n}\x1b[0m" for n in range(6)), "❯ 7"]
        self.assertIn("8 plain '❯ 7'", self.screen("dim", rows))
        self.assertEqual(self.screen("none", ["one", "two"]), "")

    def test_a_smaller_window_shows_what_is_cut_off(self):
        self.assertIn(
            "\n  Quit\n", self.out("start", "app", "--for", "Quit", *self.python(MENU))
        )
        out = self.out("resize", "app", "40x7")
        self.assertIn("日本語 menu\n[app: running; 40x7,", out)
        self.assertNotIn("Quit", out)
        self.assertIn("\n  Quit\n", self.out("resize", "app", "40x20"))

    def test_waiting_ends_when_the_text_comes(self):
        ready = self.base / "ready"
        program = f"echo loading; until [ -e {ready} ]; do sleep 0.02; done; "
        program += "echo 'größe 42'; exec sleep 60"
        self.assertIn("loading\n", self.out("start", "app", "--", "sh", "-c", program))
        waiting = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-B",
                str(SCRIPT),
                "wait",
                "app",
                "--for",
                "größe 42",
            ],
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            encoding="utf-8",
        )
        self.assertIn("loading", self.out("wait", "app", "--still", "200"))
        self.assertIsNone(waiting.poll())
        ready.touch()
        out, _ = waiting.communicate(timeout=30)
        self.assertEqual(waiting.returncode, 0)
        self.assertIn("größe 42\n[app: running;", out)
        self.out("wait", "app", "--regex", r"^größe \d+$")
        self.out("wait", "app", "--gone", "nothing")
        self.assertIn("no regular", self.refused("wait", "app", "--regex", "(", code=2))

    def test_an_old_result_is_no_answer_to_a_key(self):
        self.out("start", "app", "--for", "RESULT 0", *self.python(RESULT))
        out = self.out("send", "app", "n", "--for", "RESULT")
        self.assertIn("RESULT 1\n[app: running;", out)
        self.assertIn("'RESULT' was there before, so only a new", out)
        error = self.refused(
            "send", "app", "s", "--for", "RES", "--limit", ".6", code=3
        )
        self.assertIn("within 0.6 s; 'RES' was there before", error)
        self.assertIn("RESULT 1\n", self.out("send", "app", "c", "--for", "RESULT"))
        self.assertNotIn("before", self.out("send", "app", "n", "--for", "RESULT 2"))

    def test_what_is_typed_is_no_answer_and_can_begin_with_a_dash(self):
        program = "echo up; while read -r line; do sleep 0.3; echo got $line; done"
        self.out("start", "app", "--", "sh", "-c", program)
        for number in (1, 2):
            out = self.out("send", "app", "--text", "-x", "Enter", "--for", "-x")
            self.assertEqual(out.splitlines()[1:-1], ["-x", "got -x"] * number)
        self.out("wait", "app", "--gone", "--y")
        for nothing in ((), ("--",)):
            self.refused("send", "app", "--text", *nothing, code=2)

    def test_a_limit_that_is_reached_is_an_error_of_its_own(self):
        done = self.run_script(
            *("start", "app", "--for", "never", "--limit", "0.2"),
            *("--", "sh", "-c", "echo hello; exec sleep 60"),
        )
        self.assertEqual(done.returncode, 3)
        self.assertIn("hello\n[app: running;", done.stdout)
        self.assertEqual(done.stderr, "terminal.py: not reached within 0.2 s\n")
        self.refused("wait", "app", "--exit", "--limit", "0.1", code=3)
        self.refused("wait", "app", "--gone", "hello", "--limit", "0.1", code=3)

    def test_the_end_of_the_program_is_reported(self):
        self.out("start", "app", "--", "sh", "-c", "sleep 0.1; echo last; exit 7")
        out = self.out("wait", "app", "--exit")
        self.assertIn("last\n[app: ended with exit code 7;", out)
        done = self.run_script("wait", "app", "--for", "never")
        self.assertEqual(done.returncode, 4)
        self.assertIn("last\n", done.stdout)
        self.out("wait", "app", "--for", "last")
        self.assertIn(
            "has ended with exit code 7", self.refused("send", "app", "x", code=4)
        )
        self.assertIn("last\n", self.out("show", "app"))
        out = self.out("start", "killed", "--", "sh", "-c", "kill -9 $$")
        self.assertIn("exit code 137, which can mean signal 9;", out)
        out = self.out("start", "alone", "--", "sh", "-c", "kill -9 $PPID; sleep 60")
        self.assertIn("[alone: ended without an exit code;", out)
        self.assertEqual(
            self.out("stop", "alone"), "alone: ended without an exit code\n"
        )
        # The last words of a program are there as soon as its exit code.
        for number in range(3):
            program = f"echo word {number}; exit {number}"
            name = f"short-{number}"
            self.out(
                "start", name, "--for", f"word {number}", "--", "sh", "-c", program
            )
            self.assertIn(f"code {number};", self.out("wait", name, "--exit"))

    def test_a_password_stays_out_of_the_output(self):
        out = self.out("start", "app", "--for", "Code:", *self.python(PASSWORD))
        secret = "s3cret wörd;"
        self.refused("send", "app", "--stdin", "Enter")  # nothing came: a lost pipe
        out = self.out("send", "app", "--stdin", "Enter", stdin=secret + "\n")
        self.assertIn("Code:\nSure?\n[app: running;", out)
        self.assertNotIn(secret, " ".join(self.processes().values()))
        self.out("wait", "app", "--for", "Sure? ")  # with the space at its end
        out += self.out("send", "app", "--text", "yes", "Enter")
        out += self.out("list") + self.out("show", "app", "--all")
        self.assertIn("length 12 end ; yes\n", out)
        self.assertNotIn("s3cret", out)

    def test_every_key_arrives_as_a_key(self):
        self.out("start", "app", "--for", "ready", *self.python(BYTES, ""))
        keys = {
            **{"Enter": "\r", "Escape": "\x1b", "Tab": "\t", "BTab": "\x1b[Z"},
            **{"BSpace": "\x7f", "Space": " ", "Up": "\x1b[A", "Down": "\x1b[B"},
            **{"Left": "\x1b[D", "Right": "\x1b[C", "Home": "\x1b[1~"},
            **{"End": "\x1b[4~", "PageUp": "\x1b[5~", "PageDown": "\x1b[6~"},
            **{"Insert": "\x1b[2~", "Delete": "\x1b[3~", "F1": "\x1bOP"},
            **{"F12": "\x1b[24~", "C-c": "\x03", "M-x": "\x1bx", "C-Left": "\x1b[1;5D"},
            **{";": ";", "-": "-", "~": "~", "A": "A", "5": "5"},
        }
        out = self.out("send", "app", *keys)
        got = "".join(out.splitlines()[1:-1])
        self.assertEqual(bytes.fromhex(got), "".join(keys.values()).encode())
        for wrong in ("Entre", "ctrl+c", "F13", "日", "S-Tab", "S-a", "--txt"):
            self.assertIn("is no key", self.refused("send", "app", "Up", wrong))
        self.assertEqual(
            self.out("show", "app").splitlines()[1:-1], [got[:100], got[100:]]
        )

    def test_long_text_arrives_complete(self):
        self.out("start", "app", "--for", "ready", *self.python(COUNT))
        text = "Größe 日本;\tx\n" * 5000
        out = self.out("send", "app", "--stdin", "C-d", stdin=text + "\n")
        self.assertIn(f"got {len(text.encode())} same True", out)

    def test_a_click_is_sent_in_the_form_that_the_program_wants(self):
        for number, (switch, form) in enumerate(
            (
                (r"\x1b[?1000h\x1b[?1006h", b"\x1b[<0;40;7M\x1b[<0;40;7m"),
                (r"\x1b[?1000h", b"\x1b[M H'\x1b[M#H'"),
            )
        ):
            name = f"mouse-{number}"
            self.out("start", name, "--for", "ready", *self.python(BYTES, switch))
            out = self.out("click", name, "7", "40")
            self.assertEqual(out.splitlines()[1], form.hex())
            self.assertIn("100x30, counted", self.refused("click", name, "31", "1"))
        self.out("start", "none", "--for", "ready", *self.python(BYTES, ""))
        self.assertIn("not ask for the mouse", self.refused("click", "none", "1", "1"))

    def test_what_scrolled_away_can_be_shown(self):
        program = "for a in 1 2 3 4 5 6; do echo row $a; done; exec sleep 60"
        self.out(
            *("start", "app", "--size", "20x4", "--for", "row 6", "--"),
            *("sh", "-c", program),
        )
        self.assertEqual(self.out("show", "app").splitlines()[0], "row 4")
        out = self.out("show", "app", "--all")
        self.assertEqual(out.splitlines()[:6], [f"row {n}" for n in range(1, 7)])

    def test_a_picture_shows_colors_and_places(self):
        colored = (
            r"\033[44m blue \033[48;5;123m c123 \033[48;2;1;2;3m rgb \033[101m red \033[0m\n"
            r"\033[1;4;31ma  <b>&\033[4:3;58;5;9;3m curly\033[0m 日本 \033[7minv\033[0m "
            r"\033[8mhidden\033[0m\n\033(0lqk\033(B"
        )
        out = self.out(
            *("start", "app", "--size", "50x5", "--for", "┌─┐", "--"),
            *("sh", "-c", f"printf '{colored}'; exec sleep 60"),
        )
        self.assertIn(
            "1 blue 'blue'; 1 color 123 'c123'; 1 #010203 'rgb'; 1 bright red 'red'; "
            "2 reverse 'inv']",
            out,
        )
        self.assertEqual(terminal.cells("ก็x")[0][1].column, 1)  # a sign on the letter
        # What would steer the terminal of the reader, or turn the text around.
        row = terminal.cells("a\x9b2J\u202eb\x7f")[0]
        self.assertEqual("".join(cell.char for cell in row), "a 2J b ")
        file = self.base / "screen.svg"
        self.assertEqual(
            self.out("picture", "app", str(file)), f"{file}: 450x95 pixels\n"
        )
        tree = ElementTree.parse(file).getroot()
        texts = {}
        for node in tree.iter("{http://www.w3.org/2000/svg}text"):
            texts[node.text] = node.attrib
        self.assertEqual(texts["<b>&"]["x"], str(3 * 9))
        self.assertEqual(texts["<b>&"]["fill"], "#cd3131")
        self.assertEqual(texts["<b>&"]["font-weight"], "bold")
        self.assertNotIn("font-style", texts["<b>&"])
        self.assertEqual(texts["curly"]["font-style"], "italic")
        self.assertEqual(texts["本"]["x"], str(int(texts["日"]["x"]) + 18))
        self.assertEqual((texts["inv"]["fill"], texts["┌"]["x"]), ("#101014", "0"))
        self.assertNotIn("hidden", texts)
        fills = [node.get("fill") for node in tree]
        for fill in ("#3b78ff", "#87ffff", "#010203", "#f14c4c", "#d8d8d8"):
            self.assertIn(fill, fills)

    def test_a_png_comes_from_a_program_of_the_computer(self):
        self.out(
            "start", "app", "--for", "hello", "--", "sh", "-c", "echo hello; sleep 60"
        )
        file, log = self.base / "a picture.png", self.base / "log"
        self.assertIn("librsvg2-bin", self.refused("picture", "app", str(file)))
        self.refused("picture", "app", "screen.gif", code=2)
        self.assertFalse(file.exists())
        # The home folder is not in PATH here, as in many settings of an agent.
        own = self.home / ".local/bin"
        own.mkdir(parents=True)
        browser = f'#!{self.bin}/sh\necho "$@" >> {log}\n'
        browser += '[ "$3" != screenshot ] || echo png > "$4"\n'
        self.program(own / "agent-browser", browser)
        self.out("picture", "app", str(file))
        self.assertEqual(file.read_text(), "png\n")
        calls = log.read_text().splitlines()
        self.assertEqual(len({" ".join(call.split()[:2]) for call in calls}), 1)
        self.assertRegex(calls[0], r"^--session terminal open file:///\S+\.svg$")
        self.assertRegex(calls[1], r" set viewport 900 570$")
        self.assertRegex(calls[-1], r" close$")
        browser = f'#!{self.bin}/sh\necho "$@" >> {log}\necho no browser >&2; exit 1\n'
        self.program(own / "agent-browser", browser)
        self.assertIn("no browser", self.refused("picture", "app", str(file)))
        self.assertRegex(log.read_text().splitlines()[-1], r" close$")
        converter = f'#!{self.bin}/sh\nread -r line; echo "$line" > "$2"\n'
        self.program(self.bin / "rsvg-convert", converter)
        self.out("picture", "app", str(file))
        self.assertTrue(file.read_text().startswith("<svg "))

    def program(self, path, text):
        path.write_text(text)
        path.chmod(0o755)

    def test_sessions_of_other_folders_stay(self):
        other = self.home / "a b;#(x)#S|日"
        inner = self.project / "web"
        for path in (other, inner):
            path.mkdir()
        self.out("start", "app", *SLEEP, cwd=inner)
        here = (
            "--for",
            str(other),
            "--size",
            "200x5",
            *self.python("import os; print(os.getcwd())"),
        )
        self.out("start", "other", *here, cwd=other)
        self.out("start", "third", *SLEEP, cwd=other)
        error = self.refused("start", "app", *SLEEP, cwd=other)
        self.assertIn(f"'app' is open already: sh, running, started in {inner}.", error)
        listed = self.out("list")
        self.assertIn(f"app: sh, running, in {inner}\n", listed)
        self.assertIn(f"third: sh, running, in {other}\n", listed)
        # From a folder beside it, but in the same repository.
        (self.project / "api").mkdir()
        out = self.out("stop", "--all", cwd=self.project / "api")
        self.assertIn("app: stopped\n", out)
        self.assertIn(f"third: left open, it was started in {other}\n", out)
        self.assertNotIn("app", self.out("list"))
        self.out("stop", "third")
        self.assertIn("other: ended with", self.out("stop", "--everywhere"))
        self.assertEqual(self.out("list"), "no session is open\n")
        self.assertIn("no session 'app'", self.refused("show", "app"))

    def test_a_repository_in_the_home_folder_is_not_the_project(self):
        (self.home / ".git").mkdir()
        beside = self.home / "notes"
        beside.mkdir()
        self.out("start", "app", *SLEEP)
        self.assertIn("app: left open", self.out("stop", "--all", cwd=beside))

    def test_the_tmux_of_the_user_is_left_alone(self):
        (self.home / ".tmux.conf").write_text("set -g base-index 5\nset -g status on\n")
        for name in ("default", "pa-mine"):
            subprocess.run(
                ["tmux", "-L", name, "new-session", "-d", "-s", "main", "sleep 60"],
                env={**self.env, "TERM": "xterm"},
                check=True,
            )
        self.addCleanup(self.stop_foreign, "default", "pa-mine")
        self.env["TMUX"] = f"{self.base}/tmux-{os.getuid()}/default,1,0"
        self.out("start", "app", *SLEEP)
        self.assertIn(
            "not from here", self.refused("start", "mine", "--", "sleep", "1")
        )
        self.refused("stop", "mine")
        self.assertEqual(self.out("stop", "--everywhere"), "app: stopped\n")
        self.assertEqual(len(self.foreign("default") + self.foreign("pa-mine")), 2)

    def foreign(self, name):
        command = ["tmux", "-L", name, "list-panes", "-aF", "#{pane_pid}"]
        done = subprocess.run(command, env=self.env, capture_output=True, text=True)
        return done.stdout.split()

    def stop_foreign(self, *names):
        for name in names:
            subprocess.run(["tmux", "-L", name, "kill-server"], env=self.env)

    def test_a_program_that_ignores_signals_is_gone_after_stop(self):
        self.out("start", "app", "--for", "up", *self.python(STUBBORN))
        running = [x for x in self.processes().values() if x.startswith(sys.executable)]
        self.assertEqual(len(running), 2)  # it and its child with a session of its own
        self.assertEqual(self.out("stop", "app"), "app: stopped\n")
        left = [line for line in self.processes().values() if "program.py" in line]
        self.assertEqual(left, [])

    def kill_tmux(self, name):
        command = ["tmux", "-L", "pa-" + name, "display-message", "-p", "#{pid}"]
        done = subprocess.run(command, env=self.env, capture_output=True, text=True)
        os.kill(int(done.stdout), signal.SIGKILL)

    def test_a_program_that_outlives_its_tmux_is_found(self):
        # Of this one only the child stays, without its parent and terminal.
        child = "(trap '' HUP; exec setsid sleep 60) & echo up; exec sleep 60"
        for name, program in (
            ("app", IGNORES_HUP),
            ("away", ("--", "sh", "-c", child)),
        ):
            self.out("start", name, "--for", "up", *program)
            self.kill_tmux(name)
        out = self.out("list")
        for name in ("app", "away"):
            where = f"running without its tmux, in {self.project}\n"
            self.assertIn(f"{name}: sh, {where}", out)
        self.assertIn("'app' is open already", self.refused("start", "app", *SLEEP))
        self.assertEqual(self.out("stop", "--all"), "app: stopped\naway: stopped\n")
        self.assertEqual(self.processes(), {})
        self.assertEqual(self.out("list"), "no session is open\n")

    def test_a_number_that_was_given_out_again_is_not_ended(self):
        self.out("start", "app", *SLEEP)
        note = self.base / f"tmux-{os.getuid()}" / "pa-app.json"
        boot, *place, _ = json.loads(note.read_text())
        self.out("stop", "app")
        self.assertFalse(note.exists())
        other = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        begun = terminal.processes()[other.pid].begun
        for start, computer in (("1", boot), (begun, "started before")):
            note.write_text(json.dumps([computer, *place, [[other.pid, start]]]))
            self.assertEqual(self.out("stop", "--everywhere"), "no session is open\n")
            self.assertFalse(note.exists())
        self.assertIsNone(other.poll())
        note.write_text(json.dumps([boot, *place, [[other.pid, begun]]]))
        self.assertEqual(self.out("stop", "app"), "app: stopped\n")
        self.assertEqual(other.wait(5), -signal.SIGTERM)

    def test_a_forgotten_session_ends(self):
        self.out("start", "app", "--hours", "0.0003", *IGNORES_HUP)
        limit = time.monotonic() + 10
        while self.processes() and time.monotonic() < limit:
            time.sleep(0.05)
        self.assertEqual(self.processes(), {})
        self.assertEqual(self.out("list"), "no session is open\n")
        self.out("start", "app", *SLEEP)

    def test_wrong_use_is_refused(self):
        self.assertIn("after --", self.refused("start", "app"))
        self.assertIn("no program 'nix'", self.refused("start", "app", "--", "nix"))
        self.refused("start", "../app", "--", "sleep", "1", code=2)
        self.refused("start", "app", "--size", "0x5", "--", "sleep", "1", code=2)
        self.refused("show", "app", "more", code=2)
        self.refused("stop", code=2)
        self.assertEqual(self.out("list"), "no session is open\n")
        (self.bin / "tmux").unlink()
        self.assertIn("install the package `tmux`", self.refused("list"))


if __name__ == "__main__":
    unittest.main()
