"""Let the agent answer a message of the user before its next step.

A message that the user sends during work reaches the model at once, but a model in
the middle of a task often only thinks about it and goes on: the user sees no answer.
So before a cell of the agent runs, this looks into the record of its session. Did the
user write, and did the agent show no text since? Then the cell ends with `AnswerFirst`,
which says what to do, and the agent sends it again together with its answer. After
BLOCKS replies without a text the cells run again, so that a task never hangs on this.
With a text, the first cell prints the same rule once as a reminder.

It also counts what the cells do and prints a reminder when steps came back that could
be a script: see repeats.py.

It reads the record of this session only, keeps nothing, sends nothing and writes no
file. Whatever goes wrong in here, the cell runs as if this did not exist.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import linecache
import os
from pathlib import Path
import re
import sys
from types import CodeType
from typing import Any

from answer_first.repeats import Steps, record_of_session

BLOCKS = 2  # replies without a text that are stopped, for each message of the user
SHOWN = 70  # characters of a message
SHOWN_MESSAGES = 3
# What can be a key, password, address or link; the message is known without it.
PRIVATE = re.compile(
    r"(?<!\S)(?:\S{25,}|\S*(?:://|@)\S*|(?=\S*\d)(?=\S*[A-Za-z])\S{8,})"
)
AUTOMATIC = (  # Prime Agent wrote it, not the user
    "[autonomous-",
    "[heartbeat: ",
    "<goal_",
    "<provider_quota_",
    "Prime Agent restarted after an update.",
)
CELL = re.compile(r"<cell-(\d+)>")  # how Prime Agent names and counts the cells
HOOK = "_prime_agent_setup_answer_first"  # in `sys`: a hook of Python stays for good
RULE = """\
A question, also why something is so: answer it and go on with your work; it is no order to change that.
Do they ask what you think or what is best? Give your view and a recommendation, change nothing on that point until they decide, and go on with the rest.
An order, or a fault that they report: say in a sentence or two what you will do, then do it.
Do they want the whole task to rest, such as "stop for now"? Say so, start nothing new, stop what you still have running, run `await goal.complete()` although work is open, because an active goal wakes you again, and say what is open."""


class AnswerFirst(Exception):
    """The user wrote, and the agent showed no answer yet: this cell did not run."""


@dataclass
class Row:
    """What counts of one record of the session."""

    parent: str | None
    role: str = ""
    text: str = ""  # what the user wrote, or the start of what the agent showed
    asked: bool = False  # whether the user had written before this record


def _text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    return " ".join(b["text"] for b in content or [] if b.get("type") == "text")


def _short(text: str) -> str:
    words = PRIVATE.sub("…", " ".join(text.split()))
    return words if len(words) <= SHOWN else words[: SHOWN - 1].rstrip() + "…"


class Session:
    """The record of this session, read on from where the last look ended."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.forget()

    def forget(self) -> None:
        self.file: tuple[int, int] | None = None
        self.end = 0
        self.subagent = False
        self.rows: dict[str, Row] = {}
        self.reply = ""  # the id of the agent's newest reply
        self.cells: list[str] = []  # the code in it
        self.before: list[str] = []  # the code in earlier ones, until it is counted

    def read(self) -> None:
        with self.path.open("rb") as record:
            found = os.fstat(record.fileno())
            if self.file != (found.st_dev, found.st_ino) or found.st_size < self.end:
                self.forget()
                self.file = (found.st_dev, found.st_ino)
            record.seek(self.end)
            new = record.read()
        new = new[: new.rfind(b"\n") + 1]  # the last line can still grow
        self.end += len(new)
        for line in new.split(b"\n"):
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict) and isinstance(record.get("id"), str):
                self._add(record["id"], record)

    def _add(self, name: str, record: dict[str, Any]) -> None:
        if record.get("type") == "session":  # the first line
            self.subagent = bool(record.get("rlmDepth"))
        parent = record.get("parentId")
        before = self.rows.get(parent) if parent else None
        row = Row(
            parent, asked=bool(before and (before.asked or before.role == "user"))
        )
        self.rows[name] = row
        message = record.get("message")
        if record.get("type") != "message" or not isinstance(message, dict):
            return
        row.role = message.get("role", "")
        if row.role in ("user", "assistant"):
            text = _text(message)
            if row.role == "user" and text.startswith(AUTOMATIC):
                row.role = ""
            row.text = _short(text)
        if row.role == "assistant":
            self.reply = name
            self.before += self.cells
            self.cells = [
                str((block.get("arguments") or {}).get("code")).strip()
                for block in message.get("content") or []
                if isinstance(block, dict) and block.get("type") == "toolCall"
            ]

    def waiting(self) -> tuple[list[tuple[str, str]], bool, bool]:
        """The newest messages of the user that came together, whether the agent showed
        a text since, and whether a cell ended since. The request that started the
        session is none of them."""
        found: list[tuple[str, str]] = []
        answered = stepped = False
        name: str | None = self.reply
        while name and (row := self.rows.get(name)):
            if row.role == "user" and row.asked:
                found.append((name, row.text))
            elif row.role == "user":
                break
            elif row.role == "assistant" and row.text:
                if found:
                    break
                answered = True
            elif row.role == "toolResult" and not found:
                stepped = True
            name = row.parent
        return found[::-1], answered, stepped


class Gate:
    """Decides before each cell whether it may run."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.cell = 0  # the last one that began: its second part always runs
        self.stopped: dict[str, set[str]] = {}  # message: the replies stopped for it
        self.reminded = ""  # the last message with a reminder
        self.steps: Steps | None = None

    def check(self, cell: int, code: str) -> str | None:
        """Return a reminder to print, or None; raise AnswerFirst to stop the cell."""
        if cell <= self.cell:
            return None
        self.cell = cell
        self.session.read()
        if self.session.subagent:  # its agent writes to it, not the user
            return None
        if code.strip() not in self.session.cells:  # a cell of Prime Agent itself
            return None
        said = (self._unanswered(), self._came_back(code))
        return "\n".join(text for text in said if text) or None

    def _came_back(self, code: str) -> str | None:
        """Count the steps of this cell, and at first those of the session so far."""
        if self.steps is None:
            self.steps = Steps()
            for earlier in self.session.before:
                self.steps.add(earlier)
        self.session.before.clear()
        return self.steps.remind(code)

    def _unanswered(self) -> str | None:
        messages, answered, stepped = self.session.waiting()
        if not messages:
            return None
        newest = messages[-1][0]
        texts = [
            f'"{text}"' if text else "something without text"
            for _, text in messages[-SHOWN_MESSAGES:]
        ]
        wrote = f"The user wrote {' and '.join(texts)}"
        if answered:
            if stepped or newest == self.reminded:
                return None
            self.reminded = newest
            return (
                f"[reminder, once for each message] {wrote}. Not answered in full yet? "
                f"Do it in normal text before you change anything there.\n{RULE}"
            )
        stopped = self.stopped.setdefault(newest, set())
        if self.session.reply not in stopped:
            if len(stopped) >= BLOCKS:
                return None
            stopped.add(self.session.reply)
        raise AnswerFirst(
            f"this cell did NOT run. {wrote} and sees no answer: they never see what you "
            "think, only your normal text. Write that text now, and send the cell again "
            f"in the same reply if it still fits.\n{RULE}"
        )


def _hook(event: str, arguments: tuple[Any, ...]) -> None:
    if event != "exec" or type(code := arguments[0]) is not CodeType:
        return
    if not (cell := CELL.fullmatch(code.co_filename)):
        return
    try:
        # Prime Agent puts the code of each cell there, for its error messages.
        lines = linecache.getlines(code.co_filename)
        reminder = getattr(sys, HOOK).check(int(cell[1]), "".join(lines))
        if reminder:
            print(reminder, flush=True)
    except AnswerFirst:
        raise
    except Exception:  # a fault in here must never stop the agent
        return


def start() -> bool:
    """Look before each cell from now on.

    A new session imports this in its first cell, a continued one before that, with the
    saved state of its kernel. Outside a session it does nothing.
    """
    record = record_of_session()
    if record is None:
        return False
    known = hasattr(sys, HOOK)
    setattr(sys, HOOK, Gate(Session(record)))
    if not known:
        sys.addaudithook(_hook)
    return True
