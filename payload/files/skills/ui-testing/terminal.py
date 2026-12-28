#!/usr/bin/env python3
"""Run a terminal program in a session of its own and use it with single commands.

    terminal.py start NAME [--size 100x30] [--for TEXT] [--hours 2] -- PROGRAM [ARG...]
    terminal.py send NAME [--text TEXT | --stdin] [KEY...] [--for TEXT]
    terminal.py click NAME ROW COLUMN
    terminal.py wait NAME (--for TEXT | --gone TEXT | --regex RE | --still MS | --exit)
    terminal.py show NAME [--all]
    terminal.py resize NAME 60x15
    terminal.py picture NAME FILE.png | FILE.svg
    terminal.py list
    terminal.py stop NAME | --all | --everywhere

Stdlib only; it needs tmux 3.2 or later. Prime Agent runs commands without a terminal,
so each session is a private tmux server that stays between the commands, away from the
user's own tmux and its settings. `start`, `send`, `click`, `wait` and `resize` print the
screen when it has come to rest, or when TEXT is there: --limit 15 is how many seconds
they wait for that. `show` prints it at once.

Text goes in before the keys. Keys are Enter, Escape, Tab, Up, F5, C-c, M-x and so on.
With --stdin the text stays out of the process list: printf %s "$PASSWORD" |
terminal.py send NAME --stdin Enter

`wait --for` is content with a TEXT that is there already, `send ... --for` is not: a row
with TEXT has to come after the last key, or to change, or to go and come back.

[marked rows: ...] names the rows with another background than most, so usually the one
that is selected; [other text: ...] those with another color, bold, dim, italic or
underline. A look that more than five rows have is only counted. A picture settles it.
Behind an emoji of several characters, a picture can be shifted.

The program runs in the current folder with the current environment, but without what
Prime Agent sets for its own commands, such as NO_COLOR and EDITOR=true. Set a variable
with `-- env NAME=VALUE PROGRAM`. For the user to watch it: tmux -L pa-NAME attach -r

`list` and `stop` also know a program that goes on after its tmux was killed.

Exit codes: 0 done, 1 wrong use or no such session, 2 arguments that are not understood,
3 the limit was reached, 4 the program has ended.
"""

from __future__ import annotations

import argparse
import io
import itertools
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Any, NamedTuple

PREFIX = "pa-"  # of the socket, which tmux calls the name of the server
BOOT = Path("/proc/sys/kernel/random/boot_id")  # another one after each start
POLL = 0.04
QUIET = 0.15  # a screen that stays the same for so long has come to rest
FIELDS = (
    *("session_name", "pane_dead", "@code", "pane_pid", "pane_width", "pane_height"),
    *("cursor_x", "cursor_y", "cursor_flag", "mouse_any_flag", "mouse_sgr_flag"),
    "@started",
)
FORMAT = "|".join(f"#{{{field}}}" for field in FIELDS)
STYLED = ("-e", "-N")  # with colors, and with the spaces at the end of a row
JOINED = ("-e", "-J")  # with wrapped rows as one
# It keeps the last screen and the exit code. tmux has remain-on-exit for that, but up to
# version 3.4 it sometimes loses the code. HUP must end it when tmux ends.
KEEPER = """trap : INT QUIT
env -u TMUX -u TMUX_PANE "$@"
tmux set-option -g @code "$?"
exec tmux wait-for never"""
# TERM is for tmux to say, and curses would trust LINES and COLUMNS more than the size
# of the window.
NOT_PASSED = {"TMUX", "TMUX_PANE", "TERM", "LINES", "COLUMNS"}
# Prime Agent sets these for its commands, which nobody watches. The program gets what a
# user has, so only another value than these is passed on.
FROM_PRIME_AGENT = (
    "NO_COLOR=1 CLICOLOR=0 FORCE_COLOR=0 EDITOR=true VISUAL=true PAGER=cat "
    "GIT_EDITOR=true GIT_SEQUENCE_EDITOR=true GIT_PAGER=cat GIT_ASKPASS=true "
    "GIT_TERMINAL_PROMPTS=0 SSH_ASKPASS_REQUIRE=never DEBIAN_FRONTEND=noninteractive"
).split()
# tmux types the name of a key that it does not know as text.
KEYS = "Enter Escape BTab BSpace Space Up Down Left Right Home End PageUp PageDown"
KEYS += " Insert Delete"
KEY = re.compile(
    rf"([CMS]-)*({'|'.join(KEYS.split())}|F[1-9]|F1[0-2])|([CM]-)*(Tab|[!-~])"
)
COLORS = "black red green yellow blue magenta cyan white".split()
PALETTE = (
    "#000000 #cd3131 #0dbc79 #e5e510 #3b78ff #bc3fbc #11a8cd #e5e5e5 "
    "#666666 #f14c4c #23d18b #f5f543 #6ca4ff #d670d6 #29b8db #ffffff"
).split()
ATTRIBUTES = {1: "bold", 2: "dim", 3: "italic", 4: "underline", 7: "reverse"}
ATTRIBUTES |= {8: "hidden", 9: "strike"}
PLAIN = "plain"
FEW = 5  # so many rows with the same look are named
# What tmux prints between the control characters SO and SI.
LINE_DRAWING = dict(zip("jklmnqtuvwx`afg~", "┘┐┌└┼─├┤┴┬│◆▒°±·", strict=True))
TOKEN = re.compile(
    r"\x1b\[(?P<codes>[0-9;:]*)m"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # a link
    r"|(?P<shift>[\x0e\x0f])"
    r"|(?P<char>[^\x00-\x1f])"
)
CELL_WIDTH, CELL_HEIGHT, BASELINE = 9, 19, 14  # pixels of a picture
PAPER, INK = "#101014", "#d8d8d8"
FONTS = "'DejaVu Sans Mono','Liberation Mono','Noto Sans Mono CJK SC',monospace"

Style = dict[str, Any]


class Problem(Exception):
    def __init__(self, text: str, code: int = 1) -> None:
        super().__init__(text)
        self.code = code


@dataclass(frozen=True)
class Look:
    """What a session was at one moment. Two that are equal look the same."""

    name: str
    folder: str
    program: str
    pid: int = 0  # 0 when tmux no longer knows it
    ended: str = ""  # how the program ended, or nothing while it runs
    width: int = 0  # 0 when tmux itself is gone
    height: int = 0
    cursor: tuple[int, int] | None = None  # column and row from 0
    mouse: str = ""  # the form of events that the program asks for: "old" or "sgr"
    screen: str = ""

    @property
    def state(self) -> str:
        return self.ended or ("running" if self.width else "running without its tmux")

    @property
    def text(self) -> str:
        rows = cells(self.screen)
        return "\n".join("".join(cell.char for cell in row) for row in rows)


class Cell(NamedTuple):
    char: str
    column: int
    style: Style


class Process(NamedTuple):
    parent: int
    session: int
    begun: str  # tells a number that was given out again apart


def environment() -> dict[str, str]:
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in NOT_PASSED and f"{name}={value}" not in FROM_PRIME_AGENT
    }
    locale = env.get("LC_ALL") or env.get("LC_CTYPE") or env.get("LANG") or ""
    if not re.search(r"utf-?8", locale, re.I):
        env["LC_ALL"] = "C.UTF-8"
    return env


def tmux(name: str, *args: str, data: bytes = b"") -> str:
    command = ["tmux", "-u", "-L", PREFIX + name, "-f", "/dev/null", *args]
    try:
        done = subprocess.run(  # noqa: S603 - tmux with separate arguments, no shell
            command,
            input=data,
            capture_output=True,
            env=environment(),
            timeout=20,
            check=False,
        )
    except subprocess.TimeoutExpired:  # its text would show the arguments
        raise Problem(f"the tmux of {name!r} does not answer") from None
    if done.returncode:
        message = done.stderr.decode("utf-8", "replace").strip()
        if re.search(r"no server|can't find|\((No such file|Connection ref)", message):
            raise no_session(name)
        raise Problem(message)
    return done.stdout.decode("utf-8", "replace")


def no_session(name: str) -> Problem:
    return Problem(f"there is no session {name!r}; `list` shows the open ones")


def look(name: str, *capture: str) -> Look:
    place = ("-p", "-t", "main")
    capture = capture or STYLED
    out = tmux(
        name, "display-message", *place, FORMAT, ";", "capture-pane", *place, *capture
    )
    line, _, screen = out.partition("\n")
    values = dict(zip(FIELDS, line.split("|", len(FIELDS) - 1)))
    if not values.get("@started"):  # a tmux server from somewhere else
        raise no_session(name)
    folder, program = json.loads(values["@started"])
    dead = values["pane_dead"] == "1"
    x, y = int(values["cursor_x"]), int(values["cursor_y"])
    form = "sgr" if values["mouse_sgr_flag"] == "1" else "old"
    return Look(
        name=name,
        folder=folder,
        program=program,
        pid=0 if dead else int(values["pane_pid"]),
        ended=how_it_ended(values["@code"], dead),
        width=int(values["pane_width"]),
        height=int(values["pane_height"]),
        cursor=(x, y) if values["cursor_flag"] == "1" else None,
        mouse=form if values["mouse_any_flag"] == "1" else "",
        screen=screen,
    )


def how_it_ended(code: str, dead: bool) -> str:
    if not code:
        return "ended without an exit code" if dead else ""
    number = int(code) - 128  # what a shell reports after a signal
    known = number in signal.valid_signals()
    hint = f", which can mean signal {number}" if known else ""
    return f"ended with exit code {code}{hint}"


def look_running(name: str) -> Look:
    now = look(name)
    if now.ended:
        raise Problem(f"the program has {now.ended}", 4)
    return now


def width(char: str) -> int:
    if unicodedata.category(char) == "Mn" or char in "\u200b\u200d":
        return 0
    return 2 if unicodedata.east_asian_width(char) in "WF" else 1


def cells(screen: str) -> list[list[Cell]]:
    """The rows of a styled screen. A style goes on into the next row."""
    style: Style = {}
    drawing = False
    rows = []
    for line in screen.rstrip("\n").split("\n"):
        row: list[Cell] = []
        column = 0
        for match in TOKEN.finditer(line):
            char = match["char"]
            if match["codes"] is not None:
                style = restyle(style, match["codes"])
            elif match["shift"]:
                drawing = match["shift"] == "\x0e"
            elif char and not width(char) and row:
                row[-1] = row[-1]._replace(char=row[-1].char + char)
            elif char:
                shown = LINE_DRAWING.get(char, char) if drawing else char
                if re.match("[\x7f-\x9f\u202a-\u202e\u2066-\u2069]", char):
                    shown = " "  # it would steer the terminal that shows this
                row.append(Cell(shown, column, style))
                column += width(char)
        rows.append(row)
    return rows


def restyle(style: Style, codes: str) -> Style:
    """The style after a color sequence.

    tmux never takes one attribute back: it resets all and sets the others again.
    """
    style = dict(style)
    parts = codes.split(";")
    while parts:
        first, _, details = parts.pop(0).partition(":")
        code = int(first or 0)
        if code == 0:
            style = {}
        elif code in ATTRIBUTES:
            style[ATTRIBUTES[code]] = True
        elif code in (38, 48, 58) and not details:
            color = take_color(parts)
            if code != 58:  # the color of the underline
                style["ink" if code == 38 else "paper"] = color
        elif 30 <= code <= 37 or 90 <= code <= 97:
            style["ink"] = code - 30 if code < 90 else code - 82
        elif 40 <= code <= 47 or 100 <= code <= 107:
            style["paper"] = code - 40 if code < 100 else code - 92
        elif code in (39, 49):
            style.pop("ink" if code == 39 else "paper", None)
    return style


def take_color(parts: list[str]) -> int | str:
    """The rest of `5;number` or `2;red;green;blue`, which it takes out of the list."""
    if parts.pop(0) == "5":
        return int(parts.pop(0))
    return "#" + "".join(f"{int(parts.pop(0)):02x}" for _ in range(3))


def color_name(color: int | str) -> str:
    if not isinstance(color, int):
        return color
    if color < 16:
        return ("bright " if color > 7 else "") + COLORS[color % 8]
    return f"color {color}"


def paper(style: Style) -> str:
    if style.get("reverse"):
        return "reverse"
    return color_name(style["paper"]) if "paper" in style else PLAIN


def ink(style: Style) -> str:
    found = [name for name in ("bold", "dim", "italic", "underline") if name in style]
    found += [color_name(style["ink"])] if "ink" in style else []
    return " ".join(found) or PLAIN


def unusual(
    rows: list[list[Cell]], look_of: Callable[[Style], str]
) -> dict[str, dict[int, str]]:
    """The text of each row in each look, without the look that most rows share.

    A program can paint its whole window, and then a painted row says nothing.
    """
    found: dict[str, dict[int, str]] = {}
    for number, row in enumerate(rows, 1):
        for value, group in itertools.groupby(row, lambda cell: look_of(cell.style)):
            text = re.sub(" {3,}", "  ", "".join(cell.char for cell in group).strip())
            if re.search(r"[^ \u2500-\u259f]", text):  # more than lines and blocks
                places = found.setdefault(value, {})
                places[number] = " | ".join(filter(None, (places.get(number), text)))
    filled = {number for places in found.values() for number in places}
    most = max(found, key=lambda value: (len(found[value]), value == PLAIN), default="")
    shared = most and len(found[most]) > max(1, len(filled) / 2)
    found.pop(most if shared else PLAIN, None)
    return found


def listed(found: dict[str, dict[int, str]]) -> str:
    """The rows by name when few have the look: one of them can be the selected one."""
    out = []
    for value, places in sorted(found.items(), key=lambda item: len(item[1])):
        if len(places) > FEW:
            rows = f"{len(places)} rows from {min(places)} to {max(places)}"
            out.append(f"{value} in {rows}")
            continue
        for number, text in places.items():
            short = text if len(text) <= 48 else text[:47] + "…"
            out.append(f"{number} {value} {short!r}")
    return "; ".join(out[:8]) + (f"; and {len(out) - 8} more" if len(out) > 8 else "")


def marks(rows: list[list[Cell]]) -> list[str]:
    """Lines on the rows that stand out."""
    papers = unusual(rows, paper)
    named = {n for places in papers.values() if len(places) <= FEW for n in places}
    inks = unusual([[] if n in named else row for n, row in enumerate(rows, 1)], ink)
    lines = [f"[marked rows: {listed(papers)}]"] if papers else []
    lines += [f"[other text: {listed(inks)}]"] if inks else []
    if lines and not named:
        lines.append("[no row is marked for certain: a picture shows what is selected]")
    return lines


def trimmed(text: str) -> str:
    """Without the spaces at the end of the rows, which differ between tmux versions."""
    return re.sub(" +$", "", text, flags=re.M)


def report(now: Look, note: str = "") -> None:
    """Print the screen, one line on the program, and one on the marked rows."""
    print(trimmed(now.text).rstrip("\n"))
    cursor = "cursor hidden"
    if now.cursor:
        cursor = f"cursor row {now.cursor[1] + 1} column {now.cursor[0] + 1}"
    state = f"{now.state}; {now.width}x{now.height}, {cursor}"
    print(f"[{now.name}: {state}{'; ' + note if note else ''}]")
    for line in marks(cells(now.screen)[-now.height :]):
        print(line)
    remember(now, family(now))


def settle(name: str, before: Look | None = None, limit: float = 5) -> tuple[Look, str]:
    """Wait until the screen has changed and rests. Without `before` it was empty."""
    begun = since = time.monotonic()
    last, changed = before, False
    while True:
        time.sleep(POLL)
        now, clock = look(name), time.monotonic()
        if now != last:
            last, since = now, clock
            changed = changed or bool(before or now.screen.strip() or now.ended)
        if changed and clock - since >= QUIET:
            return now, ""
        if not changed and clock - begun >= (0.8 if before else 2):
            return now, "the screen did not change" if before else "nothing to see yet"
        if clock - begun >= limit:
            return now, "the screen is still changing"


def wait_until(
    name: str, limit: float, reached: Callable[[Look, float], bool], hint: str = ""
) -> None:
    """Wait for a condition on the screen and on how long it has been the same."""
    begun = since = time.monotonic()
    last = None
    while True:
        now, clock = look(name, *JOINED), time.monotonic()
        if now != last:
            last, since = now, clock
        if reached(now, clock - since):
            return report(look(name), f"after {clock - begun:.1f} s{hint}")
        # The exit code can arrive before the last lines of the program do.
        if now.ended and clock - since >= QUIET:
            report(look(name))
            raise Problem(f"the program ended before that{hint}", 4)
        if clock - begun >= limit:
            report(look(name))
            raise Problem(f"not reached within {limit:g} s{hint}", 3)
        time.sleep(POLL)


def wait_for_new(before: Look, text: str, limit: float) -> None:
    """Wait for a row with the text that was not there before.

    An old result can look like the new one. So the same row counts only when it was away
    in between or when there is one more of it.
    """

    def rows(now: Look) -> Counter[str]:
        return Counter(row.rstrip() for row in now.text.split("\n") if text in row)

    def reached(now: Look, _: float) -> bool:
        nonlocal old
        seen = rows(now)
        new, old = seen - old, seen & old
        return bool(new)

    old = rows(before)
    hint = f"; {text!r} was there before, so only a new or changed row counts"
    wait_until(before.name, limit, reached, hint if old else "")


def project() -> Path:
    """The repository around the current folder or else the folder itself."""
    here, home = Path.cwd(), Path.home().resolve()
    for folder in (here, *here.parents):
        if (folder / ".git").exists() and not home.is_relative_to(folder):
            return folder
    return here


def socket_of(name: str) -> Path:
    base = os.environ.get("TMUX_TMPDIR") or "/tmp"  # noqa: S108 - where tmux puts it
    return Path(base) / f"tmux-{os.getuid()}" / (PREFIX + name)


def note_of(name: str) -> Path:
    return socket_of(name).with_suffix(".json")


def remember(now: Look, wanted: dict[int, str]) -> None:
    """Write down the processes: one that ignores HUP goes on when tmux is killed."""
    draft = note_of(now.name).with_suffix(f".{os.getpid()}")
    with suppress(OSError):  # a full disk must not stop a test
        note = [BOOT.read_text(), now.folder, now.program, [*wanted.items()]]
        draft.write_text(json.dumps(note))
        draft.replace(note_of(now.name))


def noted(name: str) -> tuple[str, str, dict[int, str]]:
    """The folder, the program and the processes, unless the computer started again."""
    with suppress(OSError, ValueError):
        boot, folder, program, wanted = json.loads(note_of(name).read_text())
        if boot == BOOT.read_text():
            return folder, program, dict(wanted)
    return "", "", {}


def find(name: str) -> Look:
    """A session, also when only its processes are left."""
    try:
        return look(name)
    except Problem:
        folder, program, _ = noted(name)
        left = Look(name, folder, program)
        if family(left):
            return left
        note_of(name).unlink(missing_ok=True)
        raise


def sessions() -> list[Look]:
    found = []
    # Each has a socket, which can stay after its server, and a note.
    files = socket_of("").parent.glob(PREFIX + "*")
    for name in sorted({file.stem.removeprefix(PREFIX) for file in files}):
        with suppress(Problem):
            found.append(find(name))
    return found


def start(args: argparse.Namespace) -> None:
    if not args.program:
        raise Problem("give the program after --")
    if not shutil.which(args.program[0]):
        raise Problem(f"there is no program {args.program[0]!r}")
    refuse_open(args.name)
    options = {
        "status": "off",
        "remain-on-exit": "on",
        "history-limit": "50000",
        "default-terminal": "tmux-256color",
        "set-clipboard": "off",
    }
    command = ["start-server", ";"]
    for option, value in options.items():
        command += ["set-option", "-g", option, value, ";"]
    columns, rows = map(str, args.size)
    command += ["new-session", "-d", "-s", "main", "-x", columns, "-y", rows, "--"]
    command += ["sh", "-c", KEEPER, "sh", *map(word, args.program), ";"]
    # Only the name of the program: its arguments can hold a secret.
    started = json.dumps([str(Path.cwd()), Path(args.program[0]).name])
    command += ["set-option", "-g", "@started", started, ";"]
    # A window that the user watches keeps its size. As a global option, before there
    # is a session, `manual` ends the server of tmux 3.6a.
    command += ["set-option", "-w", "-t", "main", "window-size", "manual", ";"]
    # `stop` ends all of the program, also a server that reloads its settings on HUP.
    # tmux does the rest should this script be gone by then.
    seconds = max(1, int(args.hours * 3600))
    itself = [sys.executable, "-I", "-B", str(Path(__file__).resolve())]
    stopping = shlex.join(["setsid", "-f", *itself, "stop", args.name])
    stopping = stopping.replace("#", "##") + " >/dev/null 2>&1"
    command += ["run-shell", "-b", "-d", str(seconds), stopping, ";"]
    command += ["run-shell", "-b", "-d", str(seconds + 60), "-C", "kill-server"]
    try:
        tmux(args.name, *command)
    except Problem:
        refuse_open(args.name)  # another agent was faster
        raise
    if (text := args.awaited) is not None:
        return wait_until(args.name, args.limit, lambda now, _: text in now.text)
    return report(*settle(args.name))


def refuse_open(name: str) -> None:
    try:
        now = find(name)
    except Problem:
        try:
            tmux(name, "list-sessions")
        except Problem:
            return
        text = f"tmux has {PREFIX + name} already, not from here. Take another name"
        raise Problem(text) from None
    raise Problem(
        f"{name!r} is open already: {now.program}, {now.state}, started in "
        f"{now.folder}. Take another name, or stop it if it is yours"
    )


def word(value: str) -> str:
    """tmux takes a ";" at the end of a word for the end of the command."""
    return value[:-1] + r"\;" if value.endswith(";") else value


def send(args: argparse.Namespace) -> None:
    for key in args.keys:
        if not KEY.fullmatch(key):
            raise Problem(
                f"{key!r} is no key; text needs --text. Keys are Tab {KEYS} F1 to F12 "
                "and single characters. Before them, C- is Ctrl, M- is Alt and S- is "
                "Shift, but Shift+Tab is BTab"
            )
    text = os.fsencode(args.text or "")
    if args.stdin:  # like $(...) in a shell, it leaves out the line break at the end
        text = sys.stdin.buffer.read().removesuffix(b"\n")
    if not text and (args.stdin or not args.keys):
        raise Problem("there is nothing to send")
    before, name = look_running(args.name), args.name
    old = look(name, *JOINED)
    if text:
        paste = ("paste-buffer", "-d", "-r", "-t", "main")
        tmux(name, "load-buffer", "-", ";", *paste, data=text)
    if args.keys:
        if text and args.awaited is not None:
            settle(name, before, 1)  # what was typed is no answer to the keys
            old = look(name, *JOINED)
        tmux(name, "send-keys", "-t", "main", "--", *map(word, args.keys))
    if args.awaited is None:
        return report(*settle(name, before))
    return wait_for_new(old, args.awaited, args.limit)


def click(args: argparse.Namespace) -> None:
    before = look_running(args.name)
    if not before.mouse:
        raise Problem("the program does not ask for the mouse")
    if not (0 < args.row <= before.height and 0 < args.column <= before.width):
        raise Problem(f"the screen is {before.width}x{before.height}, counted from 1")
    if before.mouse == "sgr":
        place = f"\x1b[<0;{args.column};{args.row}"
        data = f"{place}M{place}m".encode()
    else:  # the old form has one byte for each number
        place = bytes(32 + min(number, 223) for number in (args.column, args.row))
        data = b"\x1b[M " + place + b"\x1b[M#" + place
    codes = [f"{byte:02x}" for byte in data]
    tmux(args.name, "send-keys", "-t", "main", "-H", *codes)
    report(*settle(args.name, before))


def wait(args: argparse.Namespace) -> None:
    def reached(now: Look, rest: float) -> bool:
        if args.awaited is not None:
            return args.awaited in now.text
        if args.gone is not None:
            return args.gone not in now.text
        if args.regex is not None:
            return bool(args.regex.search(trimmed(now.text)))
        if args.still is not None:
            return rest >= args.still / 1000 or bool(now.ended)
        return bool(now.ended)

    wait_until(args.name, args.limit, reached)


def show(args: argparse.Namespace) -> None:
    report(look(args.name, *STYLED, *(("-S", "-") if args.all else ())))


def resize(args: argparse.Namespace) -> None:
    before = look_running(args.name)
    size = ("-x", str(args.size[0]), "-y", str(args.size[1]))
    tmux(args.name, "resize-window", "-t", "main", *size)
    report(*settle(args.name, before))


def show_list(_: argparse.Namespace) -> None:
    found = sessions()
    if not found:
        print("no session is open")
    for now in found:
        print(f"{now.name}: {now.program}, {now.state}, in {now.folder}")


def picture(args: argparse.Namespace) -> None:
    now = look(args.name)
    drawing = draw(now)
    size = (now.width * CELL_WIDTH, now.height * CELL_HEIGHT)
    if args.file.suffix == ".png":
        write_png(drawing, args.file.absolute(), size)
    else:
        args.file.write_text(drawing, encoding="utf-8")
    print(f"{args.file}: {size[0]}x{size[1]} pixels")


def write_png(drawing: str, file: Path, size: tuple[int, int]) -> None:
    folders = [
        *os.environ.get("PATH", os.defpath).split(":"),
        f"{Path.home()}/.local/bin",
    ]
    # WSL adds the programs of Windows.
    path = ":".join(folder for folder in folders if not folder.startswith("/mnt/"))
    if converter := shutil.which("rsvg-convert", path=path):
        run([converter, "-o", str(file)], drawing)
    elif browser := shutil.which("agent-browser", path=path):
        photograph(browser, drawing, file, size)
    else:
        raise Problem(
            "a PNG needs rsvg-convert (package librsvg2-bin in Ubuntu, librsvg in Arch) "
            "or agent-browser. `show` prints the screen as text, and a name that ends "
            "with .svg gives a picture for a browser"
        )


def photograph(browser: str, drawing: str, file: Path, size: tuple[int, int]) -> None:
    command = [browser, "--session", "terminal"]
    with tempfile.TemporaryDirectory(
        prefix="prime-ui-", ignore_cleanup_errors=True
    ) as folder:
        page, settings = Path(folder, "screen.svg"), Path(folder, "settings.json")
        page.write_text(drawing, encoding="utf-8")
        settings.write_text("{}\n", encoding="utf-8")
        env = {
            # The page is a local file, so the browser itself needs no network either.
            "AGENT_BROWSER_ARGS": "--host-resolver-rules=MAP * ~NOTFOUND",
            # Without those of the user and the project.
            "AGENT_BROWSER_CONFIG": str(settings),
            "AGENT_BROWSER_IDLE_TIMEOUT_MS": "60000",
            "AGENT_BROWSER_NO_VERSION_CHECK": "1",
            # Its files go with the folder, and no other browser has the same name there.
            "AGENT_BROWSER_SOCKET_DIR": folder,
            "CHROME_CONFIG_HOME": folder,
            "TMPDIR": folder,
        }
        try:
            run([*command, "open", page.as_uri()], **env)
            run([*command, "set", "viewport", *map(str, size)], **env)
            run([*command, "screenshot", str(file)], **env)
        finally:
            with suppress(Problem):
                run([*command, "close"], **env)


def run(command: list[str], text: str = "", **variables: str) -> None:
    name = Path(command[0]).name
    try:
        done = subprocess.run(  # noqa: S603 - a program that was looked up, no shell
            command,
            input=text,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            env=dict(os.environ, **variables),
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise Problem(f"{name} took more than a minute") from None
    if done.returncode:
        raise Problem(f"{name} failed: {(done.stderr or done.stdout).strip()}")


def draw(now: Look) -> str:
    """The screen as SVG."""
    out = []
    for number, row in enumerate(cells(now.screen)):
        for style, group in itertools.groupby(row, lambda cell: cell.style):
            out += draw_part(list(group), number * CELL_HEIGHT, style)
    if now.cursor:
        x, y = now.cursor[0] * CELL_WIDTH, now.cursor[1] * CELL_HEIGHT
        out.append(box(x, y, CELL_WIDTH, CELL_HEIGHT, 'fill="none" stroke="#ffffff"'))
    wide, high = now.width * CELL_WIDTH, now.height * CELL_HEIGHT
    head = f'width="{wide}" height="{high}" viewBox="0 0 {wide} {high}"'
    paper = box(0, 0, wide, high, f'fill="{PAPER}"')
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" {head} font-family="{FONTS}" '
        f'font-size="15">{paper}\n' + "\n".join(out) + "\n</svg>\n"
    )


def box(x: int, y: int, wide: int, high: int, paint: str) -> str:
    return f'<rect x="{x}" y="{y}" width="{wide}" height="{high}" {paint}/>'


def draw_part(part: list[Cell], y: int, style: Style) -> list[str]:
    """Neighbouring cells with one style."""
    ink, paper = html_color(style.get("ink")), html_color(style.get("paper"))
    if style.get("reverse"):
        ink, paper = paper or PAPER, ink or INK
    x = part[0].column * CELL_WIDTH
    wide = sum(width(cell.char[0]) for cell in part) * CELL_WIDTH
    out = [box(x, y, wide, CELL_HEIGHT, f'fill="{paper}"')] if paper else []
    if style.get("hidden"):
        return out
    paint = f'fill="{ink or INK}"'
    paint += ' opacity=".6"' if style.get("dim") else ""
    for name, line in (("underline", BASELINE + 2), ("strike", BASELINE - 5)):
        if style.get(name):
            out.append(box(x, y + line, wide, 1, paint))
    paint += ' font-weight="bold"' if style.get("bold") else ""
    paint += ' font-style="italic"' if style.get("italic") else ""
    for column, text in words(part):
        length = sum(map(width, text)) * CELL_WIDTH
        out.append(
            f'<text x="{column * CELL_WIDTH}" y="{y + BASELINE}" textLength="{length}" '
            f'lengthAdjust="spacingAndGlyphs" {paint}>{escape(text)}</text>'
        )
    return out


def words(part: Iterable[Cell]) -> list[tuple[int, str]]:
    """The words with their columns, because SVG joins spaces.

    A character that is not ASCII can come from a font with another width, so each one
    stands alone.
    """
    found: list[tuple[int, str]] = []
    joined = False
    for char, column, _ in part:
        plain = "!" <= char <= "~"
        if plain and joined:
            found[-1] = (found[-1][0], found[-1][1] + char)
        elif char != " ":
            found.append((column, char))
        joined = plain
    return found


def html_color(color: int | str | None) -> str:
    if not isinstance(color, int):
        return color or ""
    if color < 16:
        return PALETTE[color]
    if color > 231:
        return "#" + f"{8 + 10 * (color - 232):02x}" * 3
    parts = (color - 16) // 36, (color - 16) // 6 % 6, (color - 16) % 6
    return "#" + "".join(f"{55 + 40 * part if part else 0:02x}" for part in parts)


def processes() -> dict[int, Process]:
    found = {}
    for pid in (int(name) for name in os.listdir("/proc") if name.isdigit()):
        with suppress(OSError):  # it can end at any time
            text = Path(f"/proc/{pid}/stat").read_text(errors="replace")
            state, parent, _, session, *more = text.rpartition(")")[2].split()
            if state not in "ZX":  # ended, but its parent has not asked
                found[pid] = Process(int(parent), int(session), more[15])
    return found


def alive(wanted: dict[int, str], now: dict[int, Process]) -> dict[int, str]:
    """Those that still run. A number that was given out again has another start time."""
    return {
        pid: begun
        for pid, begun in wanted.items()
        if pid in now and now[pid].begun == begun
    }


def family(now: Look) -> dict[int, str]:
    """The processes that are certainly of a session, with their start times.

    From the first one of the terminal and those of the last note: all that they started
    and all that share a process session with them, which nobody can join from outside.
    """
    everything = processes()
    more = {now.pid} & everything.keys()
    more |= alive(noted(now.name)[2], everything).keys()
    found: set[int] = set()
    while more:
        found |= more
        shared = {everything[pid].session for pid in found} - {0}
        more = {
            pid
            for pid, process in everything.items()
            if process.parent in found or process.session in shared
        } - found
    return {pid: everything[pid].begun for pid in found}


def end(now: Look) -> bool:
    """Stop a session with all its processes, also those that ignore signals."""
    left = family(now)
    remember(now, left)  # should this script be stopped before it is done
    with suppress(Problem):  # it can end by itself at any time
        tmux(now.name, "kill-server")  # its programs get HUP
    for number in (0, signal.SIGTERM, signal.SIGKILL):  # 0 does nothing
        for pid in alive(left, processes()):
            with suppress(OSError):
                os.kill(pid, number)
        limit = time.monotonic() + 1  # so long it has to clean up
        while (left := alive(left, processes())) and time.monotonic() < limit:
            time.sleep(POLL)
    socket_of(now.name).unlink(missing_ok=True)
    if not left:
        note_of(now.name).unlink(missing_ok=True)
    more = f", but these processes still run: {[*left]}" if left else ""
    print(f"{now.name}: {now.ended or 'stopped'}{more}")
    return not left


def stop(args: argparse.Namespace) -> None:
    found = [find(args.name)] if args.name else sessions()
    if not found:
        print("no session is open")
    here, done = project(), True
    for now in found:
        if args.all and not Path(now.folder).is_relative_to(here):
            print(f"{now.name}: left open, it was started in {now.folder}")
        else:
            done = end(now) and done
    if not done:
        raise Problem("not everything has ended")


def size_of(value: str) -> tuple[int, int]:
    match = re.fullmatch(r"([1-9]\d{0,2})x([1-9]\d{0,2})", value)
    if not match:
        raise argparse.ArgumentTypeError("a size is COLUMNSxROWS, such as 100x30")
    return int(match[1]), int(match[2])


def name_of(value: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}", value):
        raise argparse.ArgumentTypeError("a name has small letters, digits and hyphens")
    return value


def pattern_of(value: str) -> re.Pattern[str]:
    try:
        return re.compile(value, re.M)
    except re.error as exc:
        raise argparse.ArgumentTypeError(f"no regular expression: {exc}") from None


def picture_of(value: str) -> Path:
    if not value.endswith((".png", ".svg")):
        raise argparse.ArgumentTypeError("a picture ends with .png or .svg")
    return Path(value)


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(required=True, metavar="COMMAND")

    def add(call: Callable[[argparse.Namespace], None], title: str) -> Any:
        command = commands.add_parser(title)
        command.set_defaults(call=call)
        if title not in ("list", "stop"):
            command.add_argument("name", type=name_of)
        return command

    def add_limit(command: Any) -> None:
        command.add_argument("--limit", type=float, default=15, metavar="SECONDS")

    def add_for(command: Any) -> None:
        command.add_argument("--for", dest="awaited", metavar="TEXT")

    command = add(start, "start")
    command.add_argument("--size", type=size_of, default=(100, 30))
    add_for(command)
    command.add_argument(
        "--hours", type=float, default=2, help="when a forgotten session ends"
    )
    add_limit(command)
    command = add(send, "send")
    text = command.add_mutually_exclusive_group()
    text.add_argument("--text")
    text.add_argument("--stdin", action="store_true")
    add_for(command)
    add_limit(command)
    command = add(click, "click")
    command.add_argument("row", type=int)
    command.add_argument("column", type=int)
    command = add(wait, "wait")
    condition = command.add_mutually_exclusive_group(required=True)
    add_for(condition)
    condition.add_argument("--gone", metavar="TEXT")
    condition.add_argument(
        "--regex", type=pattern_of, metavar="RE", help="rows have no spaces at the end"
    )
    condition.add_argument("--still", type=int, metavar="MS")
    condition.add_argument("--exit", action="store_true")
    add_limit(command)
    command = add(show, "show")
    command.add_argument("--all", action="store_true", help="also what scrolled away")
    command = add(resize, "resize")
    command.add_argument("size", type=size_of)
    command = add(picture, "picture")
    command.add_argument("file", type=picture_of)
    add(show_list, "list")
    which = add(stop, "stop").add_mutually_exclusive_group(required=True)
    which.add_argument("name", type=name_of, nargs="?")
    which.add_argument("--all", action="store_true", help="all of this project")
    which.add_argument("--everywhere", action="store_true", help="all of this user")

    program: list[str] = []
    if "--" in argv:
        split = argv.index("--")
        argv, program = argv[:split], argv[split + 1 :]
    given, values = [], iter(argv)
    for value in values:  # argparse takes a text that begins with "-" for an option
        if value in ("--text", "--for", "--gone", "--regex"):
            value = "=".join((value, *itertools.islice(values, 1)))
        given.append(value)
    args, rest = parser.parse_known_args(given)
    # argparse of Python 3.11 cannot mix options with a list of words.
    if args.call is send:
        args.keys = rest
    elif rest:
        parser.error(f"not understood: {' '.join(rest)}")
    if program and args.call is not start:
        parser.error("only `start` takes a program after --")
    args.program = program
    return args


def main(argv: list[str]) -> int:
    args = parse(argv)
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        if not shutil.which("tmux"):
            raise Problem("tmux is missing: install the package `tmux` of the system")
        args.call(args)
    except (Problem, OSError) as exc:
        sys.stdout.flush()
        print(f"terminal.py: {exc}", file=sys.stderr)
        return exc.code if isinstance(exc, Problem) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
