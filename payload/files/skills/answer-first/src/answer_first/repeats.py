"""Find the steps that the agent does again and again, so that it saves them as a script.

`gate.py` counts them in the Python of a session and prints what `Steps.remind` says;
`next_step.py` of the `agentic-code-qa` skill names them once more before a review.

A step is what one cell does: the commands that it runs and the programs that it writes
for the moment. Looking, waiting and the scripts of this setup are no steps, and one
command of a tool is none either: nobody needs a script for that.

A cell can hold a password, in a file that it writes or as an argument. So a step is named
by its programs with their subcommands and by the functions that it calls, and never by a
line, a value or another argument.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import re
from typing import Any
import warnings

TIMES = 3  # a step came back when it was done so often
AGAIN = 3  # the agent is told again when it was done so many times more often
PAUSE = 30  # cells between two reminders about the same step
COMMANDS = 2  # of a step, at least
LINES = 6  # of a program, at least
ALIKE = 0.6  # the part that two steps have in common
SHOWN = 3
LONGEST = 10_000  # letters of a shell text, without the files that it writes
REMINDER = """\
[steps that came back] You did again in this session: {steps}.
Before you do that once more, make it a script with parameters and a test, and use that from then on: `script-library` skill, Save a script. Its section "Where a script goes" says whether it belongs to this project or to your library.
No script fits, because it will not come back or one command of an existing tool does it? Then say in one sentence why not, and go on."""
SHELL = {"bash", "sh", "run", "Popen", "call", "check_call", "check_output"}
# They look, wait or move around; git has the rules and scripts of its own skill.
NO_WORK = set(
    "[ awk basename break cat cd command cut date df diff dirname do done du echo else env"
    " esac exit export false fi file find for function git grep head if jq kill less local"
    " ls lsof mkdir nl pgrep pkill printf ps pstree pwd read readlink realpath return rg rm"
    " set shift sleep sort source ss stat tail tee test then timeout top tr tree true type"
    " umask uniq until unset uptime wait wc which while xxd".split()
)
LOOKS = {"ps", "logs", "inspect", "stats", "status", "images", "ls", "list", "version"}
LOOKS |= {"view", "watch", "show", "info"}  # subcommands that only look
BEFORE = {"sudo", "exec", "do", "then", "else", "!"}  # a command can follow them
# Words after which one more belongs to the name, such as `npm run build`.
GROUPS = {
    "compose",
    "run",
    "exec",
    "image",
    "container",
    "buildx",
    "npx",
    "uvx",
    "bunx",
}
GROUPS |= {"pr", "issue", "release", "workflow", "repo"}
INTERPRETERS = {"bash", "node", "perl", "python", "python3", "ruby", "sh", "uv"}
OURS = ".prime/agent/skills/"  # also a script that was saved already
HEREDOC = re.compile(
    r"(?<!<)<<(?!<)-?[ \t]*(['\"]?)(\w+)\1[^\n]*\n(.*?)(?:\n[ \t]*\2\b|\Z)", re.S
)
WORD = re.compile(r"[a-z][a-z:_-]*", re.I)
QUOTED = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", re.S)  # in a shell command
CALLED = re.compile(r"(?<![\w.])((?:[A-Za-z_]\w{0,29}\.)?[A-Za-z_]\w{0,29})\(")
TEXT = re.compile(r"\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|`[^`\n]*`")
# Lines of a program that only wait, look, load or show.
IDLE = re.compile(
    r"rlm\.|asyncio\.sleep|\bprint\(|console\.log|\.(?:poll|tail|output)\b|\bbash\("
    r"|^(?:import|from|const \{?[\w, ]+\}? = require|for \w+ in \w+:|try:|else:|[\])}]+)"
)


@dataclass
class Step:
    """A kind of step, and how often it was done."""

    parts: list[frozenset[str]]  # of each time
    name: str
    program: bool
    times: int = 1
    told: int = 0  # how often it was done when the agent was last told
    cell: int = 0  # and in which cell that was


@dataclass
class Steps:
    """The steps of a session so far."""

    known: list[Step] = field(default_factory=list)
    cells: int = 0

    def add(self, code: str) -> list[Step]:
        """Count what this cell does and return its steps."""
        self.cells += 1
        done: list[Step] = []
        for parts, name, program in work(code):
            step = next(
                (s for s in self.known if s.program == program and _alike(s, parts)),
                None,
            )
            if step is None:
                step = Step([], name, program, times=0)
                self.known.append(step)
            if step in done:  # one cell does a step once
                continue
            step.parts = [*step.parts[-3:], parts]
            step.times += 1
            step.name = name
            done.append(step)
        return done

    def remind(self, code: str) -> str | None:
        """Count this cell; say so when a step of it came back. About the same step not
        again until it was done many times more."""
        now = []
        for step in self.add(code):
            rested = not step.told or self.cells - step.cell >= PAUSE
            if step.times >= max(TIMES, AGAIN * step.told) and rested:
                step.told, step.cell = step.times, self.cells
                now.append(f"{step.times} times {step.name}")
        return REMINDER.format(steps="; ".join(now)) if now else None

    def came_back(self) -> list[Step]:
        found = [step for step in self.known if step.times >= TIMES]
        return sorted(found, key=lambda step: -step.times)


def _alike(step: Step, parts: frozenset[str]) -> bool:
    return any(
        len(parts & old) >= COMMANDS and len(parts & old) >= ALIKE * len(parts | old)
        for old in step.parts
    )


def work(code: str) -> list[tuple[frozenset[str], str, bool]]:
    """What a cell does: its commands as one step, and each program that it holds."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(code)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return []
    found = []
    commands: list[str] = []
    programs = []
    shell = []
    own = code.splitlines()  # without the texts that go over several lines
    commanded = set()  # the texts that are a shell command, and so no program
    for node in ast.walk(tree):
        if isinstance(node, (ast.Constant, ast.JoinedStr)) and node.end_lineno:
            for number in range(node.lineno, node.end_lineno - 1):
                own[number] = ""
        if isinstance(node, ast.Call) and node.args:
            called = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if called in SHELL and (text := _string(node.args[0])):
                shell.append(text)
                commanded.add(id(node.args[0]))
                commanded |= {id(part) for part in ast.walk(node.args[0])}
        elif "/tmp/" in code and id(node) not in commanded:  # noqa: S108 - only reads
            if (text := _string(node)).count("\n") >= LINES:
                programs.append(text)
    programs.append("\n".join(own))
    for text in shell:
        programs += [body for _, _, body in HEREDOC.findall(text)]
        commands += _commands(HEREDOC.sub("\n", text)[:LONGEST])
    commands = list(dict.fromkeys(commands))
    if len(commands) >= COMMANDS:
        more = ", …" if len(commands) > SHOWN else ""
        name = ", ".join(f"`{command}`" for command in commands[:SHOWN]) + more
        found.append((frozenset(commands), name, False))
    for program in programs:
        lines = _lines(program)
        # A text that calls nothing is a file, such as settings, and no program.
        calls = list(dict.fromkeys(CALLED.findall("\n".join(lines.values()))))
        if len(lines) >= LINES and calls:
            most = sorted(calls, key=lambda call: "." not in call)[:SHOWN]
            names = ", ".join(f"`{call}`" for call in most)
            name = f"a program of about {len(lines)} lines with {names}"
            found.append((frozenset(lines), name, True))
    return found


def _string(node: ast.AST) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(_string(part) or "0" for part in node.values)
    return ""


def _unquoted(quoted: re.Match[str]) -> str:
    """One plain word, such as a file, without its quotes; nothing of another text."""
    text = quoted[0][1:-1]
    return text if re.fullmatch(r"[\w./-]+", text) else "…"


def _commands(text: str) -> list[str]:
    """The commands of a shell text that do work: the program and its subcommand."""
    found = []
    text = re.sub(r"(?m)^\s*#.*$", "", re.sub(r"\\\n", " ", text))
    text = QUOTED.sub(_unquoted, text)
    for command in re.split(r"\n|&&|\|\||;|(?<!>)&(?!>)", text):
        words = command.split("|")[0].strip("(){} \t").split()
        while words and (re.match(r"\w+=", words[0]) or words[0] in BEFORE):
            words = words[1:]
        if words and words[0] == "timeout":
            words = words[2:]
        if not words or words[0].startswith("#") or OURS in command:
            continue
        program = words[0].strip("\"'").rsplit("/", 1)[-1]
        if program in NO_WORK or not re.fullmatch(r"[A-Za-z][\w.+-]*", program):
            continue
        plain = [program]
        for word in words[1:] if "pass" not in program else ():
            if program in INTERPRETERS and re.fullmatch(r"[\w./-]+\.\w+", word):
                plain.append(re.sub(r"\d+", "0", word.rsplit("/", 1)[-1]))
                break
            if word == "-m" and len(plain) == 1:  # a module of Python
                plain.append(word)
                continue
            if not WORD.fullmatch(word):
                break
            plain.append(word)
            if len(plain) == 3 or not {"-m", *GROUPS} & {*plain[:-1], word}:
                break
        if len(plain) > 1 and plain[-1] in LOOKS:
            continue
        if program not in INTERPRETERS or len(plain) > 1:
            found.append(" ".join(plain))
    return found


def _lines(program: str) -> dict[str, str]:
    """The lines of a program that do something: {without numbers: as it is}, both
    without texts."""
    found = {}
    for line in program.splitlines():
        line = TEXT.sub("…", line).strip()
        if (
            len(line) >= 8
            and not line.startswith(("#", "//"))
            and not IDLE.search(line)
        ):
            found.setdefault(re.sub(r"\d+", "0", line), line)
    return found


def _cells(record: Path, since: float) -> list[str]:
    """The code that ran in the record of a session from this moment on."""
    found = {}
    with record.open(encoding="utf-8", errors="replace") as lines:
        for number, line in enumerate(lines):
            stopped = "this cell did NOT run" in line  # by gate.py
            if '"toolCall"' not in line and not stopped:
                continue
            try:
                row = json.loads(line)
                message: Any = row["message"]
                if message["role"] == "toolResult":
                    found.pop(message["toolCallId"], None)
                    continue
                moment = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
                blocks = [b for b in message["content"] if b["type"] == "toolCall"]
                codes = {
                    b.get("id", (number, place)): str(b["arguments"]["code"])
                    for place, b in enumerate(blocks)
                }
            except (ValueError, LookupError, TypeError, AttributeError):
                continue
            if message["role"] == "assistant" and moment.timestamp() >= since:
                found.update(codes)
    return list(found.values())


def record_of_session() -> Path | None:
    """Where Prime Agent writes the session of this kernel."""
    name = os.environ.get("RLM_SESSION_ID")
    if not name:
        return None
    if folder := os.environ.get("PRIME_AGENT_SESSION_DIR"):
        return Path(folder) / f"{name}.jsonl"
    agent = os.environ.get("PRIME_AGENT_CODING_AGENT_DIR") or "~/.prime/agent"
    return Path(agent).expanduser() / "sessions" / f"{name}.jsonl"


def in_session(since: float = 0) -> list[Step]:
    """The steps that came back in the session in which this program runs."""
    record = record_of_session()
    if record is None or not record.is_file():
        return []
    steps = Steps()
    for code in _cells(record, since):
        steps.add(code)
    return steps.came_back()
