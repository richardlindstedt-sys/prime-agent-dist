#!/usr/bin/env python3
"""The script library: scripts that earlier tasks saved so that later ones reuse them.

Each is a skill, a folder with SKILL.md, scripts and their tests: for all projects in
~/.prime/agent/skills, for one project in its .prime/agent/skills. Stdlib only.

`check` proves that Prime Agent can load a skill and that its tests pass, and keeps
that in the folder; a later change of the files makes it count as unchecked again.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import runpy
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

# These come with the setup, which restores them; they are not part of the library.
SETUP_SKILLS = (
    "agentic-code-qa",
    "answer-first",
    "code-navigation",
    "delivery-pipeline",
    "project-docs",
    "script-library",
    "ui-testing",
    "version-control-workflows",
)
RECORD = "project-sources.json"  # what project_sources.py installed from elsewhere
STAMP = ".checked"  # what `check` found, for exactly these files
REMOVED = ".removed"  # where a removed folder was
SKIPPED = {".git", "__pycache__", "node_modules", ".venv"}
CODE = {".py", ".sh", ".bash", ".js", ".mjs", ".ts", ".rb", ".pl", ".ps1", ".go"}
TEMPLATES = {"assets", "templates"}  # files for new projects, with tests of their own
# In images and CI systems, nobody's own.
CONTAINER_HOME_RE = re.compile(r"/(?:home/(?:node|runner|vscode)|root)(?![\w-])")
NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
DAY_RE = re.compile(r"\d{4}-\d\d-\d\d")
TEST_SECONDS = 120
MAX_TEXT = 5 << 20  # bytes; project_sources.py refuses a larger record
SHOWN = 300
# `unittest discover` skips a file name with a hyphen, and scripts are named so.
RUN_TESTS = (
    "import sys, unittest; sys.path.insert(0, sys.argv[1]); "
    "unittest.main(module=None, argv=sys.argv[1:])"
)


class LibraryError(Exception):
    pass


def shared_folder() -> Path:
    return Path.home() / ".prime" / "agent" / "skills"


def library_folders(where: Path) -> list[tuple[Path, str]]:
    """The library of the project around `where`, if any, and that for all projects."""
    shared = shared_folder()
    found = [(shared, "all projects")]
    for folder in (where, *where.parents):
        own = folder / ".prime" / "agent" / "skills"
        if folder == Path.home():
            break
        if own.is_dir() and own.resolve() != shared.resolve():
            return [(own, "this project"), *found]
        if (folder / ".git").exists():
            break
    return found


def _text(path: Path) -> str:
    """The text of a file. In a repository of somebody else, a link to a device without
    an end can stand in its place."""
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_TEXT:
        raise ValueError(f"no file, or a very large one: {path}")
    return path.read_text(encoding="utf-8")


def _sources(folder: Path) -> dict[str, str]:
    """The project source of each skill that came from one, as the record beside this
    folder says."""
    record = folder.with_name(RECORD)
    try:
        keys = [] if record.is_symlink() else json.loads(_text(record))["items"].keys()
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return {}
    pairs = [key.split("/skill:") for key in keys]
    return {pair[1]: pair[0] for pair in pairs if len(pair) == 2}


def _fields(text: str) -> dict[str, str]:
    """`name` and `description` of a SKILL.md, or why they cannot be read."""
    parts = re.split(r"(?m)^---[ \t]*$", text, maxsplit=2)
    if len(parts) < 3 or parts[0].strip():
        return {}
    found: dict[str, str] = {}
    for key, first, more in re.findall(
        r"(?m)^(name|description):[ \t]*(.*)"
        r"((?:\n[ \t]+[^ \t\n].*|\n[ \t\n]*(?=\n[ \t]))*)",
        parts[1],
    ):
        value = " ".join([first, *more.split("\n")]).strip()
        if re.fullmatch(r"[>|][-+\d]*\s*", first):
            value = more
        elif value[:1] == '"':
            try:
                value = str(json.loads(value))
            except ValueError:
                found["problem"] = (
                    f'`{key}` is no valid YAML; inside double quotes, write \\" for " '
                    "and \\\\ for \\"
                )
        elif re.fullmatch(r"'(?:[^']|'')*'", value):
            value = value[1:-1].replace("''", "'")
        # A # at its beginning makes a comment of it, and the next line the value.
        elif re.search(r":(?: |$)| #|^[\[\]{},|>&*!%@`'#]|^[-?] ", value):
            found["problem"] = (
                f"put the text of `{key}` in double quotes, it is no valid YAML"
            )
        if re.search(r"\n *\t", more):
            found["problem"] = f"`{key}` goes on after a tab; write it on one line"
        found[key] = " ".join(value.split())
    return found


@dataclass
class Script:
    folder: Path
    scope: str
    source: str = ""  # the project source that it came from

    @property
    def name(self) -> str:
        return self.folder.name

    @property
    def fields(self) -> dict[str, str]:
        text = (self.folder / "SKILL.md").read_text(encoding="utf-8", errors="replace")
        return _fields(text)

    @property
    def description(self) -> str:
        return self.fields.get("description", "")

    def files(self) -> list[Path]:
        return sorted(
            path
            for path in self.folder.rglob("*")
            if path.is_file()
            and path.name not in (STAMP, REMOVED)
            and SKIPPED.isdisjoint(path.relative_to(self.folder).parts)
        )

    def code(self) -> list[Path]:
        return [
            path
            for path in self.files()
            if path.suffix in CODE
            and TEMPLATES.isdisjoint(path.relative_to(self.folder).parts[:-1])
        ]

    def fingerprint(self) -> str:
        digest = hashlib.sha256()
        for path in self.files():
            content = hashlib.sha256(path.read_bytes()).hexdigest()
            digest.update(f"{path.relative_to(self.folder)}\0{content}\n".encode())
        return digest.hexdigest()

    def checked(self) -> str | None:
        """The day of the check that these files passed, "" when they changed since."""
        try:
            stamp = json.loads(_text(self.folder / STAMP))
            # One for all projects may contain less. An older stamp does not say it.
            for_all = self.scope == "all projects"
            if for_all and stamp.get("for", self.scope) != self.scope:
                return ""
            # Anybody can write the stamp of a project, so nothing else is printed.
            valid = DAY_RE.fullmatch(stamp["on"]) and (
                stamp["files"] == self.fingerprint()
            )
            return stamp["on"] if valid else ""
        except FileNotFoundError:
            return None
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            RecursionError,
        ):
            return ""

    def state(self) -> str:
        day = self.checked()
        if day:
            # The stamp is a file of the project: it proves no check on this computer.
            own = self.scope == "this project"
            return f"checked {day}" + " according to the project" * own
        return (
            "never checked" if day is None else "changed or failed since its last check"
        )

    def changed_after(self, moment: float) -> bool:
        return any(path.stat().st_mtime >= moment for path in self.files())


def saved(where: Path) -> list[Script]:
    """Every saved script that applies in `where`; a project's own come first."""
    found: dict[str, Script] = {}
    for folder, scope in library_folders(where):
        if not folder.is_dir():
            continue
        # Skills for all projects are never installed from a source.
        sources = _sources(folder) if scope == "this project" else {}
        for skill in sorted(folder.iterdir()):
            ours = folder == shared_folder() and skill.name in SETUP_SKILLS
            if not ours and (skill / "SKILL.md").is_file():
                script = Script(skill, scope, sources.get(skill.name, ""))
                found.setdefault(skill.name, script)
    return list(found.values())


def in_library(where: Path) -> list[Script]:
    """The saved scripts that were checked once; other skills never were."""
    scripts = [script for script in saved(where) if not script.source]
    # `check` refuses a name with a line break; with a stamp, somebody wrote that.
    scripts = [script for script in scripts if script.name.isprintable()]
    return [script for script in scripts if script.checked() is not None]


def _hides(where: Path) -> list[str]:
    """Scripts of this project with the name of one for all projects. Prime Agent
    shows a session only the one of the project."""
    own = [script.name for script in saved(where) if script.scope == "this project"]
    return [name for name in own if (shared_folder() / name / "SKILL.md").is_file()]


def _short(text: str, length: int = SHOWN) -> str:
    return text if len(text) <= length else text[: length - 3].rstrip() + "..."


def _line(text: str) -> str:
    """Words of a file that anybody can have written, on one line."""
    return "".join(letter if letter.isprintable() else "?" for letter in text)[:64]


def find(where: Path, name: str) -> Script:
    scripts = {script.name: script for script in saved(where)}
    if name in scripts:
        return scripts[name]
    if name in SETUP_SKILLS:
        raise LibraryError(f"{name} comes with the setup, which would restore it")
    near = [other for other in scripts if name in other]
    near = near or difflib.get_close_matches(name, scripts, n=3, cutoff=0.5)
    hint = f"; did you mean {' or '.join(near)}?" if near else ""
    raise LibraryError(f"the library has no script {name}{hint}")


def _removed_folder() -> Path:
    return shared_folder().with_name("removed-scripts")


def _removed() -> list[str]:
    folder = _removed_folder()
    if not folder.is_dir():
        return []
    return sorted(path.name for path in folder.iterdir() if (path / REMOVED).is_file())


def show_list(where: Path) -> str:
    scripts = in_library(where)
    names = {script.name for script in scripts}
    rest = [script for script in saved(where) if script.name not in names]
    others = [_line(script.name) for script in rest if not script.source]
    foreign = [f"{_line(s.name)} ({_line(s.source)})" for s in rest if s.source]
    lines = [f"Script library, {len(scripts)} in it:"]
    if not scripts:
        lines = [
            "The script library is empty. It grows with the work: the steps of a task "
            "that could come back are saved as a lesson the first time, and as a script "
            "the second time."
        ]
    for script in scripts:
        text = _short(script.description) or "NO DESCRIPTION, so Prime Agent ignores it"
        lines.append(f"- {script.name} (for {script.scope}, {script.state()}): {text}")
    if others:
        lines.append(
            "Other skills in the same folder, never checked by the library: "
            f"{', '.join(others)}"
        )
    if foreign:
        lines.append(
            "Installed from a source, according to the project's record; "
            f"project_sources.py of the skill project-docs removes them: {', '.join(foreign)}"
        )
    if hides := _hides(where):
        lines.append(
            "In this project, its own takes the place of yours for all projects: "
            f"{', '.join(map(_line, hides))}"
        )
    if removed := _removed():
        lines.append(f"Removed, `restore <name>` brings one back: {', '.join(removed)}")
    return "\n".join(lines)


def show(script: Script) -> str:
    names = [str(path.relative_to(script.folder)) for path in script.files()]
    text = (script.folder / "SKILL.md").read_text(encoding="utf-8", errors="replace")
    more = f" and {len(names) - 20} more" if len(names) > 20 else ""
    return (
        f"{script.name}, for {script.scope}, {script.state()}\n"
        f"Folder: {script.folder}\nFiles: {', '.join(names[:20])}{more}\n\n{text.strip()}"
    )


def _text_problems(script: Script) -> list[str]:
    """Secrets and, in a script for all projects, home folders. In a project's own
    repository only secrets are forbidden."""
    contract = runpy.run_path(
        str(Path(__file__).resolve().parents[1] / "agentic-code-qa" / "contract.py")
    )
    problems = []
    for_all = script.scope == "all projects"
    for path in script.files():
        try:
            lines = path.read_text(encoding="utf-8").split("\n")
        except (UnicodeDecodeError, OSError):
            continue
        for number, line in enumerate(lines, 1):
            place = f"{path.relative_to(script.folder)}:{number}"
            if contract["SECRET_RE"].search(line):
                problems.append(f"{place} looks like a secret; take it out")
            elif for_all and contract["names_home_folder"](
                CONTAINER_HOME_RE.sub("", line)
            ):
                problems.append(
                    f"{place} names a home folder; make it a parameter, and use a "
                    "temporary folder in a test"
                )
    return problems[:10]


def _run_tests(script: Script) -> tuple[int, list[str]]:
    """Run every test in an empty folder, so that none depends on today's project."""
    tests = [
        path
        for path in script.code()
        if path.name.startswith("test_") and path.suffix in (".py", ".sh")
    ]
    commands = [
        ["bash", str(path)]
        if path.suffix == ".sh"
        else ["python3", "-B", "-c", RUN_TESTS, str(path.parent), path.stem]
        for path in tests
    ]
    if not commands:
        return 0, [
            f"it has code but no test; write scripts/test_{script.name.replace('-', '_')}"
            ".py with unittest (or test_*.sh): other values than in this task, and a "
            "wrong input"
        ]
    count, problems = 0, []
    with tempfile.TemporaryDirectory(prefix="prime-library-") as empty:
        for path, command in zip(tests, commands, strict=True):
            try:
                done = subprocess.run(  # noqa: S603 - the tests of the skill, no shell
                    command,
                    cwd=empty,
                    env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    errors="replace",
                    timeout=TEST_SECONDS,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                problems.append(f"no end after {TEST_SECONDS} s: {path.name}")
                continue
            output = (done.stdout + done.stderr).strip()
            ran = re.search(r"(?m)^Ran (\d+) tests?", output)
            number = int(ran[1]) if ran else int(command[0] == "bash")
            count += number
            if number == 0:
                problems.append(f"{path.name}: no test ran; write them with unittest")
            elif done.returncode:
                problems.append(f"a test failed in {path.name}:\n{output[-1500:]}")
    return count, problems


def check(script: Script) -> str:
    """Prove that the skill can be loaded, is general and works; keep the result."""
    if script.checked() is not None:  # it stays in the library, but not as checked
        (script.folder / STAMP).write_text("{}\n", encoding="utf-8")
    fields, problems = script.fields, []
    if "problem" in fields:
        problems.append(f"SKILL.md: {fields['problem']}")
    if fields.get("name") != script.name or not NAME_RE.fullmatch(script.name):
        problems.append(
            f"SKILL.md starts with --- and has `name: {script.name}`, as the folder: "
            "lowercase letters, digits and single hyphens"
        )
    text = fields.get("description", "")
    if not 1 <= len(text) <= 1024 or "use when" not in text.lower():
        problems.append(
            "SKILL.md needs a `description` of at most 1024 characters: what it does "
            'and "Use when ..." with the words of such a task; later tasks find it only '
            "by that"
        )
    problems += _text_problems(script)
    before, count = script.fingerprint(), 0
    if script.code():
        count, failed = _run_tests(script)
        problems += failed
    if script.fingerprint() != before:
        problems.append("its tests change files in its own folder; use a temporary one")
    if problems:
        listed = "\n".join(f"- {problem}" for problem in problems)
        raise LibraryError(f"{script.name} is not ready:\n{listed}")
    day = f"{datetime.now():%Y-%m-%d}"
    stamp = {"files": before, "tests": count, "on": day, "for": script.scope}
    (script.folder / STAMP).write_text(json.dumps(stamp) + "\n", encoding="utf-8")
    ran = f"{count} test{'s' * (count != 1)} passed" if count else "no code to test"
    if script.scope == "this project":
        ran += f"; commit the folder with its {STAMP}, or nobody else is offered it"
    return (
        f"OK: {script.name} is ready for {script.scope} ({ran}). New sessions know it "
        "(/new starts one); in this one, run it by its path."
    )


def remove(script: Script) -> str:
    if script.folder.is_symlink():
        script.folder.unlink()
        return (
            f"Removed the link {script.name}. The files that it led to are untouched."
        )
    place, number = _removed_folder() / script.name, 1
    while place.exists():  # an earlier one with this name can come back too
        number += 1
        place = place.with_name(f"{script.name}-{number}")
    place.parent.mkdir(mode=0o700, exist_ok=True)
    shutil.move(script.folder, place)
    (place / REMOVED).write_text(f"{script.folder}\n", encoding="utf-8")
    os.utime(place)  # the cleaner counts from here
    return (
        f"Removed {script.name}, for {script.scope}. `restore {place.name}` brings it "
        "back during the next 30 days. A running session still names it, one after "
        "/new does not. Does a lesson name it "
        f'(`rlm.harness.search("{script.name}", "memory", limit=5, global_=True)`)? '
        "Then write the steps there again, or delete that lesson."
    )


def restore(name: str) -> str:
    place = _removed_folder() / name
    if Path(name).name != name or not (place / REMOVED).is_file():
        names = ", ".join(_removed()) or "none"
        raise LibraryError(f"no removed script {name}; there are: {names}")
    target = Path((place / REMOVED).read_text(encoding="utf-8").strip())
    if target.exists():
        raise LibraryError(f"the library has another {name} by now: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(place, target)
    (target / REMOVED).unlink()
    return f"Restored {target.name}. New sessions know it (/new starts one)."


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="List, show, check, remove or restore the scripts that earlier "
        "tasks saved for later ones."
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="list",
        choices=["list", "show", "check", "remove", "restore"],
        help="remove keeps the script for 30 days; restore brings it back",
    )
    parser.add_argument("name", nargs="?", help="Name of the script, not for list")
    args = parser.parse_args(argv)
    if (args.name is None) != (args.command == "list"):
        parser.error("list takes no name, every other command needs one")
    where = Path.cwd()
    try:
        if args.command == "list":
            print(show_list(where))
        elif args.command == "restore":
            print(restore(args.name))
        else:
            action = {"show": show, "check": check, "remove": remove}[args.command]
            script = find(where, args.name)
            if script.source and args.command != "show":
                source = _line(script.source)
                raise LibraryError(
                    f"{_line(script.name)} came from the project source {source}, so it "
                    "is not part of the library. `project_sources.py remove "
                    f"{shlex.quote(source)} --skill {shlex.quote(script.name)}` (skill "
                    "project-docs) takes it out"
                )
            print(action(script))
    except (LibraryError, OSError) as exc:
        print(f"library.py: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
