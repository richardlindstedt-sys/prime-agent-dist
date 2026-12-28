"""Find what a change leaves behind in the rest of the project.

The checks of a project, the tools that it lists and its documentation have to follow
when a language, file, command or setting comes or goes. contract.py and next_step.py
load this file: `snapshot` describes the project when a task begins, `gaps` says what
the uncommitted change leaves behind, and `mentions` names the documents to look at. It
only reads and runs no project code. A wrong finding teaches the agent to ignore the
right ones, so everywhere below it rather misses something.
"""

from __future__ import annotations

import os
import re
import runpy
import subprocess
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path, PurePosixPath
from posixpath import basename, dirname, join, normpath, splitext
from typing import Any, NamedTuple
from urllib.parse import unquote

SCAN_SCRIPT = Path(__file__).resolve().parent / "repo_scan.py"
ENVIRONMENT_FILE = "ENVIRONMENT.md"
GIT = ("git", "--no-pager", "-c", "core.fsmonitor=false", "-c", "core.quotePath=true")
GIT += ("-c", "diff.autoRefreshIndex=false")  # it would write
DIFF = ("diff", "--raw", "-p", "-z", "-U0", "-M", "-l400", "--no-color")
DIFF += ("--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/")
DIFF += ("--submodule=short",)
MAX_OUTPUT = 20_000_000  # bytes of one Git command; what has more is not looked at
MAX_NAMES = 400  # of each kind that a change removes
MAX_LINES = 5000  # of the documentation that can name one of them
MAX_PLACES = 5
LONG_LINE = 2000  # characters; such a line is generated
SPECIAL_RE = re.compile(r"[\\.*+?(){}\[\]|^$]")  # in the patterns of `git grep -E`

# --- What is documentation ---------------------------------------------------------

DOC_SUFFIXES = (".md", ".mdx", ".markdown", ".rst", ".adoc", ".asciidoc")
DOC_PATTERNS = (*(f"*{suffix}" for suffix in DOC_SUFFIXES), "README*", "*/README*")
DOC_PATHS = tuple(f":(icase){pattern}" for pattern in DOC_PATTERNS)
# The contracts of tasks quote what a change removes.
OTHER_PATHS = (".", ":(exclude).prime/agent/contracts")
OTHER_PATHS += tuple(f":(exclude,icase){pattern}" for pattern in DOC_PATTERNS)
DOC_FOLDERS = {"doc", "docs", "documentation"}
# Files and folders that tell what was, so that old names belong in them.
HISTORY_RE = re.compile(
    r"(?:.*[-_. ])?(?:change-?logs?|changes|history|news|releases|release[-_ ]?notes?"
    r"|what-?s-?new|migrat(?:ing|ions?)|upgrad(?:e|es|ing)|deprecat(?:ed|ions?)|adrs?"
    r"|decisions?|rfcs?|proposals?|archived?|blog|_?posts|versioned[-_]docs|tasks|todo"
    r"|roadmap)(?:[-_. ].*)?|\d{4}-\d\d-\d\d.*",
    re.I,
)
# The same for a paragraph and for a heading.
OLD_RE = re.compile(
    r"\b(?:removed|renamed|deprecated|formerly|previously|no longer|used to|obsolete"
    r"|legacy|replaced|superseded|was called|dropped|discontinued"
    r"|version(?:added|changed|removed))\b",
    re.I,
)
OLD_HEADING_RE = re.compile(
    rf"{OLD_RE.pattern}|change-?logs?|release notes|what.?s new|history|breaking"
    r"|migrat\w+ (?:from|to)|upgrading|deprecat",
    re.I,
)
ITEM_RE = re.compile(r"\s*(?:\||[-*+] |\d+[.)] )")  # of a table or list
CODE_RE = re.compile(r"(`+)(.+?)\1|<code[^>]*>(.+?)</code>")
LINK_RE = re.compile(
    r"\]\(\s*<?([^)\s>]+)"  # [text](target)
    r"|^\s{0,3}\[[^\]]+\]:\s*<?([^\s>]+)"  # [label]: target
    r"|(?:href|src)=[\"']([^\"']+)[\"']"
    r"|\.\. (?:\|[^|]+\| )?(?:include|literalinclude|image|figure)::\s*(\S+)"
    r"|:(?:doc|download):`(?:[^`<]*<)?([^`<>]+)>?`"
    r"|`[^`<]*<([^`<>\s]+)>`_"
    r"|\b(?:link|xref|image|include)::?([^\s\[]+)\["
)
WORD_RE = re.compile(r"[^\s\"'`()<>\[\]{},;|=]+")

# --- What a change can remove --------------------------------------------------------

HUNK_RE = re.compile(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
SETTING_RE = re.compile(r"\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b")
# Other programs read these, so a document can name them without the project.
FOREIGN_SETTING_RE = re.compile(
    r"NODE_(?:ENV|OPTIONS|PATH)|NO_(?:COLOR|PROXY)|CLICOLOR_FORCE|FORCE_COLOR"
    r"|HTTPS?_PROXY|(?:GIT|PIP|NPM|XDG|LC|LD|SSH)_\w+|DOCKER_(?:HOST|BUILDKIT|CONFIG)"
    r"|JAVA_(?:HOME|OPTS)"
)
OPTION_RE = re.compile(r"(?<![\w-])--([a-z0-9][\w-]*)")
# Where a program says which options it has, unlike a line that calls another program.
OPTION_CALL_RE = re.compile(
    r"add_argument|add_option|option\w*\(|\.on\(|\barg\w*\(|parser|yargs|flag", re.I
)
QUOTED_OPTION_RE = re.compile(r"[\"'](?:-\w[,|/ ]+)?--([a-z0-9][\w-]*)")
CASE_OPTION_RE = re.compile(r"^\s*\(?(?:-[\w-]+\s*\|\s*)*--([a-z0-9][\w-]*)=?\*?[\s|)]")
NAMED_OPTION_RE = re.compile(
    r"(?:\.long\(|\blong\s*=\s*|[Ff]lags?(?:\(\))?\.\w+\((?:&?[\w.]+,\s*)?"
    r"|(?:InputOption|[aA]ddOption)\(\s*)[\"']([a-z0-9][\w-]*)[\"']"
)
# Words before the name of a program.
RUNNERS = {
    "$",
    ">",
    "%",
    "#",
    "usage:",
    "sudo",
    "env",
    "python",
    "python3",
    "node",
    "php",
}
RUNNERS |= {"ruby", "bash", "sh", "uv", "uvx", "npx", "bunx", "pnpm", "yarn", "poetry"}
RUNNERS |= {"pipenv", "bundle", "run", "exec", "-m"}
OTHER_PROGRAMS = {"git", "gh", "curl", "wget", "ssh", "rsync", "tar", "kubectl", "helm"}
OTHER_PROGRAMS |= {
    "terraform",
    "aws",
    "az",
    "gcloud",
    "psql",
    "pytest",
    "test",
    "tests",
}
MANIFEST_PATHS = {
    "make target": ("*akefile", "*.mk"),
    "just recipe": (":(icase)*justfile", "*.just"),
    "package.json script": ("package.json", "*/package.json"),
}
# How a document calls these commands.
COMMANDS = {
    "make target": re.compile(r"(?<![\w./-])make ([\w./-]+)"),
    "just recipe": re.compile(r"(?<![\w./-])just ([\w-]+)"),
    "package.json script": re.compile(
        r"(?<![\w./-])(?:(?:npm|pnpm|yarn|bun) (?:run|run-script) "
        r"|npm (?=test|start)|(?:pnpm|yarn) )([\w:.-]+)"
    ),
}
COMMAND_STARTS = {
    "make target": ("make ",),
    "just recipe": ("just ",),
    "package.json script": ("run ", "run-script ", "npm ", "pnpm ", "yarn "),
}

# --- What a language or a manifest leaves behind -----------------------------------------

# What works only with this lock file.
LOCKED = {
    "npm lockfile": r"npm ci",
    "pnpm lockfile": r"pnpm",
    "yarn lockfile": r"yarn",
    "bun lockfile": r"bun (?:install|i|ci)",
    "uv lockfile": r"uv (?:sync|lock)",
    "poetry lockfile": r"poetry",
}
# For each stack of repo_scan.py its languages, and what works only with its manifest.
STACKS = {
    "node": (
        {"JavaScript/TypeScript"},
        r"(?:npm|pnpm|yarn|bun) (?:ci|run|test)",
    ),
    "python": ({"Python"}, r"uv (?:sync|lock)|poetry (?:install|run)"),
    "go": ({"Go"}, r"go (?:build|test|vet|mod)"),
    "rust": ({"Rust"}, r"cargo (?:build|test|check|clippy|fmt)"),
    "ruby": ({"Ruby"}, r"bundle (?:install|exec)"),
    "java": ({"Java", "Kotlin"}, r"mvnw?|gradlew?"),
    "php": ({"PHP"}, r"composer (?:install|update|run)"),
    "dotnet": ({".NET"}, r"dotnet (?:build|test|restore|publish|format)"),
}
# These run the code of a language, with or without a manifest.
RUNTIMES = {"node", "bun", "deno", "python3", "ruby", "java", "php", "go", "cargo"}
RUNTIMES |= {"dotnet"}
# These call the tools of the project too, although they are manifests.
CALLS_RE = re.compile(
    r"GNUmakefile|[Mm]akefile|.+\.mk|\.?[Jj]ustfile|(?:.+\.)?Dockerfile(?:\..+)?"
)
INTERPRETERS = {"Python": "python", "Ruby": "ruby", "PHP": "php"}
INTERPRETERS |= {"JavaScript/TypeScript": "node|deno|bun"}
COMMENT_RE = re.compile(r"\s*(?:#|//|;|REM\b|::)")
# In every other project, a document that names one of these means another file.
COMMON_NAME_RE = re.compile(
    r"(?:index|main|mod|lib|app|setup|config|conftest|settings|utils?|types|__\w+__)\.\w+"
    r"|\.\w+|[^.]+"
)

Item = tuple[str, list[str]]  # a message, and the words that settle it


class Name(NamedTuple):
    """Something that a document can name."""

    kind: str  # "path", "setting", "option" or one of COMMANDS
    text: str


class Hunk(NamedTuple):
    path: str
    removed: list[str]
    start: int  # line number of the first added line
    added: list[str]


class Place(NamedTuple):
    path: str
    line: int
    text: str


class Line(NamedTuple):
    """A line of a document, taken apart."""

    folder: str
    text: str
    code: list[str]
    prose: str
    before: str = ""  # the start of a command that goes on in this line


class Gone(NamedTuple):
    """What a change removed: files and folders with their new names, and other names."""

    paths: dict[str, str]
    names: set[Name]


class State(NamedTuple):
    """Which files are looked at: those of the index, or those in the worktree."""

    root: Path
    staged: bool

    def files(self) -> set[str]:
        new = [] if self.staged else ["--others", "--exclude-standard"]
        listed = _git(self.root, "ls-files", "-z", "--cached", *new) or ""
        return {name.rstrip("/") for name in listed.split("\0") if name}

    def grep(
        self, words: Iterable[str], paths: Iterable[str], new: bool = True
    ) -> list[Place] | None:
        """The lines with one of these words, in the files of these pathspecs; `new`
        adds the files that Git does not know yet. None when it is too much."""
        where = ["--cached"] if self.staged else ["--untracked"] * new
        return _grep(self.root, where, words, paths)


# --- Git ---------------------------------------------------------------------------


def _git(root: Path, *args: str) -> str | None:
    """What Git prints; None when it fails or prints too much."""
    environment = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")
    try:
        with subprocess.Popen(  # noqa: S603 - fixed read-only git command, no shell
            [*GIT, *args],
            cwd=root,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as process:
            output = process.stdout.read(MAX_OUTPUT + 1) if process.stdout else b""
            if len(output) > MAX_OUTPUT:
                process.kill()
                return None
    except (OSError, ValueError):
        return None
    # These two end with 1 when they find nothing.
    good = (0, 1) if args[0] in ("grep", "check-ignore") else (0,)
    if process.returncode not in good:
        return None
    return output.decode("utf-8", "surrogateescape")


def _grep(
    root: Path, where: list[str], words: Iterable[str], paths: Iterable[str]
) -> list[Place] | None:
    options = ("-z", "-n", "-I", "-E", "--no-color", "--no-recurse-submodules")
    # Git takes a hundred times longer for as many patterns of their own.
    pattern = "|".join(
        SPECIAL_RE.sub(r"\\\g<0>", word) for word in dict.fromkeys(words)
    )
    output = _git(root, "grep", *options, "-e", pattern, *where, "--", *paths)
    if output is None:
        return None
    places = []
    for line in output.split("\n"):
        path, number, text = (*line.split("\0", 2), "", "")[:3]
        if number.isdecimal() and len(text) <= LONG_LINE:
            places.append(Place(path, int(number), text.rstrip("\r")))
    return places


def _unquoted(name: str) -> str:
    """A path that Git writes in quotes when it has unusual characters."""
    name = name.rstrip("\t")
    if not name.startswith('"'):
        return name
    raw = name[1:-1].encode("ascii", "replace").decode("unicode_escape")
    return os.fsdecode(raw.encode("latin-1", "replace"))


def _diff(state: State, paths: Iterable[str]) -> tuple[dict[str, str], list[Hunk]]:
    """What the change does to these files: the removed and renamed ones, with their new
    names, and the changed lines."""
    cached = ["--cached"] if state.staged else []
    output = _git(state.root, *DIFF, *cached, "HEAD", "--", *paths) or ""
    head, _, patch = output.partition("\0\0")
    gone = {}
    fields = iter(head.split("\0"))
    for entry in fields:
        status, path = entry.rpartition(" ")[2][:1], next(fields, "")
        new = next(fields, "") if status in ("R", "C") else ""
        if status in ("R", "D"):
            gone[path] = new
    return gone, _hunks(patch)


def _hunks(patch: str) -> list[Hunk]:
    hunks: list[Hunk] = []
    path, removed, added = "", 0, 0
    for line in patch.split("\n"):
        if removed and line.startswith("-"):
            hunks[-1].removed.append(line[1:])
            removed -= 1
        elif added and line.startswith("+"):
            hunks[-1].added.append(line[1:])
            added -= 1
        elif line.startswith(("--- ", "+++ ")):
            path = path if line[4:] == "/dev/null" else _unquoted(line[4:])[2:]
        elif match := HUNK_RE.match(line):
            removed, added = int(match[1] or 1), int(match[3] or 1)
            hunks.append(Hunk(path, [], int(match[2]), []))
    return hunks


# --- What a change removes -----------------------------------------------------------


def _is_document(path: str) -> bool:
    name = basename(path).lower()
    return name.endswith(DOC_SUFFIXES) or name.startswith("readme")


def _is_own_file(scan: dict[str, Any], path: str) -> bool:
    """Whether a file is no test, no sample and of nobody else."""
    folders = path.lower().split("/")[:-1]
    # Below docs/, a folder about testing has no tests.
    docs = next((n for n, part in enumerate(folders) if part in DOC_FOLDERS), None)
    tests = scan["TEST_DIRS"].intersection(folders[:docs])
    return not (tests or (scan["SAMPLE_DIRS"] | scan["FOREIGN_DIRS"]) & set(folders))


def _is_current(scan: dict[str, Any], path: str) -> bool:
    """Whether a document of the project says how it is now."""
    parts = path.split("/")
    return (
        _is_own_file(scan, path)
        and scan["SKIP_DIRS"].isdisjoint(parts)
        and not any(HISTORY_RE.fullmatch(splitext(part)[0]) for part in parts)
    )


def _is_old_text(path: str) -> bool:
    """A changelog without the suffix of a document."""
    stem, suffix = splitext(basename(path))
    return suffix in ("", ".txt") and HISTORY_RE.fullmatch(stem) is not None


def _parents(paths: Iterable[str]) -> set[str]:
    folders = {dirname(path) for path in paths}
    return {
        str(up) for folder in folders for up in PurePosixPath(f"{folder}/x").parents
    }


def _gone_paths(state: State, gone: dict[str, str]) -> dict[str, str]:
    """The files and folders that are not there any more, with their new names."""
    # What only Git forgot, such as a local setting, is still there.
    gone = {
        path: new
        for path, new in gone.items()
        if not os.path.lexists(state.root / path)
    }
    if not gone:
        return {}
    files = state.files() - gone.keys()
    folders: dict[str, set[str]] = {
        up: set() for up in _parents(gone) - _parents(files)
    }
    for path, new in gone.items():
        while (up := dirname(path)) in folders:
            new = dirname(new) if basename(path) == basename(new) else ""
            folders[up].update([new] if new else [])
            path = up
    # The parts of a folder can go to different places.
    return {
        up: "".join(new) if len(new) == 1 else "" for up, new in folders.items()
    } | gone


def _defined_options(lines: list[str]) -> set[str]:
    """The options that these lines of a program give to it."""
    found = set()
    for line in lines:
        found.update(NAMED_OPTION_RE.findall(line), CASE_OPTION_RE.findall(line))
    if any("--" in line for line in lines) and any(map(OPTION_CALL_RE.search, lines)):
        found.update(o for line in lines for o in QUOTED_OPTION_RE.findall(line))
    return found


def _defined_commands(path: str, text: str) -> Iterator[Name]:
    """The commands that this part of a manifest defines."""
    name = basename(path)
    if name.lower().endswith("makefile") or name.endswith(".mk"):
        rules = re.findall(r"^([^\s#:=][^#:=]*):(?!=)", text, re.M)
        yield from (Name("make target", t) for rule in rules for t in rule.split())
    elif name.lower().endswith("justfile") or name.endswith(".just"):
        recipes = re.findall(r"^@?([\w-]+)(?: [^:=]*)?:(?!=)", text, re.M)
        yield from (Name("just recipe", recipe) for recipe in recipes)
    elif name == "package.json":
        keys = re.findall(r"^\s*\"([\w:.-]+)\"\s*:\s*\"", text, re.M)
        yield from (Name("package.json script", key) for key in keys)


def _is_program(scan: dict[str, Any], path: str) -> bool:
    """Whether the settings in a file are its own. What a workflow, a Makefile or a file
    for a hosting provider sets is often for another program."""
    name = PurePosixPath(path)
    return (
        name.suffix in ("", *scan["LANGUAGE_OF"])
        and not path.startswith(".")
        and not name.name.lower().endswith("makefile")
        and not scan["TEST_FILE_RE"].fullmatch(name.name)
    )


def _gone_names(scan: dict[str, Any], hunks: list[Hunk]) -> set[Name]:
    """The settings, options and commands in the removed lines and not in the added
    ones. Some of them can still stand elsewhere."""
    names: set[Name] = set()
    kept: set[Name] = set()
    own = {path for path in {h.path for h in hunks} if _is_own_file(scan, path)}
    for hunk in hunks:
        if hunk.path not in own:
            continue
        removed = [line for line in hunk.removed if len(line) <= LONG_LINE]
        old, new = "\n".join(removed), "\n".join(hunk.added)
        if _is_program(scan, hunk.path):
            names.update(Name("setting", text) for text in SETTING_RE.findall(old))
        kept.update(Name("setting", text) for text in SETTING_RE.findall(new))
        names.update(Name("option", f"--{o}") for o in _defined_options(removed))
        kept.update(Name("option", f"--{o}") for o in OPTION_RE.findall(new))
        names.update(_defined_commands(hunk.path, old))
        kept.update(_defined_commands(hunk.path, new))
    return {
        name for name in names - kept if not FOREIGN_SETTING_RE.fullmatch(name.text)
    }


def _still_there(state: State, names: set[Name]) -> set[Name]:
    """Those of the names that a file which is no documentation still has."""
    found = {name for name in names if name.kind in COMMANDS}
    found = _still_defined(state, found) if found else set()
    ways = {name: _spellings(name) for name in names if name.kind not in COMMANDS}
    words = [word for spelled in ways.values() for word in spelled]
    places = state.grep(words, OTHER_PATHS) if words else []
    if places is None:  # too much to look at, so nothing is certain
        return names
    for place in places:
        if _is_old_text(place.path):
            continue
        for name, spelled in ways.items():
            if name not in found and any(
                word in place.text and re.search(pattern, place.text)
                for word, pattern in spelled.items()
            ):
                found.add(name)
    return found


def _still_defined(state: State, names: set[Name]) -> set[Name]:
    paths = [path for kind in {n.kind for n in names} for path in MANIFEST_PATHS[kind]]
    places = state.grep([""], paths)
    if places is None:
        return names
    defined = {name for p in places for name in _defined_commands(p.path, p.text)}
    # A rule for many targets, and one whose names Make finds out later.
    rules = [re.escape(name.text) for name in defined if "%" in name.text]
    rules = [re.compile(rule.replace("%", ".+")) for rule in rules]
    if any("$" in name.text for name in defined):
        rules.append(re.compile(".+"))
    return {
        name
        for name in names
        if name in defined
        or (name.kind == "make target" and any(r.fullmatch(name.text) for r in rules))
    }


def _spellings(name: Name) -> dict[str, str]:
    """How the code can write a setting or an option: words, each with the pattern that
    says whether a line has it."""
    if name.kind == "option":
        base = name.text[2:].removeprefix("no-")
        words = [f"--{base}", f"no-{base}", f"no-]{base}", f'"{base}"', f"'{base}'"]
        if "-" in base:
            first, *more = base.split("-")
            camel = "".join(part.capitalize() for part in more)
            words += [base.replace("-", "_"), first + camel, first.capitalize() + camel]
        return {word: _whole(word) for word in words}
    # The code can add the first part itself, as in `prefix + "SERVER_PORT"`.
    parts = name.text.split("_")
    ends = ["_".join(parts[n:]) for n in range(1, max(2, len(parts) - 1))]
    words = [name.text, *(f"{quote}{end}{quote}" for end in ends for quote in "\"'")]
    # Some libraries read DATABASE_URL into a field `database_url: str`.
    field = name.text.lower()
    typed = {field: rf"^\s*{field}\s*:\s*[\w.\[\]| ]+(?:=|$)"}
    return {word: _whole(word) for word in words} | typed


def _whole(word: str) -> str:
    return rf"(?<!\w){re.escape(word)}(?![\w-])"


def _ignored(state: State, paths: list[str]) -> set[str]:
    """Those that Git ignores now: a build or the user makes them."""
    if not paths:
        return set()
    output = _git(state.root, "check-ignore", "--no-index", "--", *paths) or ""
    return set(map(_unquoted, output.split("\n")))


# --- What the documentation names ------------------------------------------------------


def _targets(text: str) -> Iterator[tuple[str, bool]]:
    """The links of a line, and whether each one starts at the root."""
    for match in LINK_RE.finditer(text):
        target = unquote(next(filter(None, match.groups()), ""))
        target = re.split(r"[#?]", target, maxsplit=1)[0]
        if target and "://" not in target and not target.startswith("//"):
            yield target.lstrip("/"), target.startswith("/")


def _path_words(code: str) -> Iterator[str]:
    """The words of a command or text that can be a path in the project."""
    for word in WORD_RE.findall(code):
        word = re.sub(r"(?::\d+(?:-\d+)?|#.*)$", "", word.rstrip(".:!?*"))
        if word and "://" not in word and word[0] not in "~/$@%\\*-":
            yield word


def _paths_in(line: Line, paths: Iterable[str]) -> set[str]:
    """Those of the paths that a line names.

    A name without a folder, such as setup.py, counts only beside the document: elsewhere
    it often is a file of the reader.
    """
    named = set()
    for target, from_root in _targets(line.text):
        path = normpath(join("" if from_root else line.folder, target))
        ends = () if splitext(path)[1] else DOC_SUFFIXES
        named.update((path, *(path + end for end in ends)))
    for word in (word for part in line.code for word in _path_words(part)):
        single = "/" not in word.removeprefix("./").rstrip("/")
        if not single or "/" in word or "." in word or word[0].isupper():
            named.add(normpath(join(line.folder, word)))
            named.update(() if single else (normpath(word),))
    return named.intersection(paths)


def _own_programs(scan: dict[str, Any], state: State) -> set[str]:
    """What the programs of the project can be called: like a file or folder of it."""
    paths = [PurePosixPath(path) for path in state.files()]
    names = {part for path in paths for part in (*path.parts[:-1], path.stem)}
    others = {
        tool for kind in scan["NEEDS"].values() for tools in kind for tool in tools
    }
    own = {name.lstrip(".").casefold() for name in (*names, state.root.name)}
    return own - others - OTHER_PROGRAMS


def _is_own(command: str, own: set[str]) -> bool:
    """Whether an option after this start of a command is for the project's program."""
    for word in re.split(r"[|;&]+\s", command)[-1].split():
        word = word.strip("`'\"()[]{}<>,").casefold()
        if word in RUNNERS or not word or re.match(r"\w+=", word):
            continue
        if word.startswith("-"):
            break  # no program is named, as in a list of options
        return splitext(basename(word))[0].lstrip(".") in own or word == "."
    return True


def _names_in(line: Line, own: set[str] | None) -> Iterator[Name]:
    """The settings, options and commands that a line names. Without `own`, the options
    of other programs count too."""
    text = re.sub(r"\w+://\S+", "", line.text)
    yield from (Name("setting", setting) for setting in SETTING_RE.findall(text))
    yield from (Name("option", f"--{o}") for o in OPTION_RE.findall(line.prose))
    for part in line.code:
        for match in OPTION_RE.finditer(part):
            before = line.before + part[: match.start()]
            if own is None or _is_own(before, own):
                yield Name("option", match[0])
        for kind, pattern in COMMANDS.items():
            yield from (Name(kind, name) for name in pattern.findall(part))


def _named(line: Line, gone: Gone, own: set[str] | None = None) -> set[Name]:
    paths = {Name("path", path) for path in _paths_in(line, gone.paths)}
    return paths | gone.names.intersection(_names_in(line, own))


def _words(gone: Gone) -> list[str]:
    """What stands in every line that names something of this."""
    words = []
    for path in sorted(gone.paths, key=lambda p: (p.count("/"), p))[:MAX_NAMES]:
        stem, suffix = splitext(basename(path))
        words.append(stem if suffix in DOC_SUFFIXES else stem + suffix)
    for name in sorted(gone.names)[:MAX_NAMES]:
        words += [start + name.text for start in COMMAND_STARTS.get(name.kind, ("",))]
    return words


def _code_blocks(scan: dict[str, Any], path: str, lines: list[str]) -> set[int]:
    """The numbers of the lines that are code."""
    suffix = splitext(path)[1].lower()
    if suffix not in (".rst", ".adoc", ".asciidoc"):
        plain = scan["_without_code"]("\n".join(lines))
        return {n for n, line in enumerate(lines, 1) if line and not plain[n - 1]}
    code, inside = set(), False
    for number, line in enumerate(lines, 1):
        if suffix != ".rst" and re.fullmatch(r"-{4,}|\.{4,}", line):
            inside = not inside
        elif inside or line.startswith(("  ", ".. option::")):
            code.add(number)
    return code


def _is_about_old(
    lines: list[str], headings: list[tuple[int, int, str]], number: int
) -> bool:
    """Whether a line is about something old: its paragraph or entry, what that is a part
    of, or a heading above says so."""
    first = last = number - 1
    while first and lines[first - 1].strip() and not ITEM_RE.match(lines[first]):
        first -= 1
    while last + 1 < len(lines) and lines[last + 1].strip():
        if ITEM_RE.match(lines[last + 1]):
            break
        last += 1
    around = lines[first : last + 1]
    indent = min(len(line) - len(line.lstrip()) for line in around)
    for line in reversed(lines[:first]):
        if not indent:
            break
        width = len(line) - len(line.lstrip())
        if line.strip() and width < indent:
            around.append(line)
            indent = width
    if any(map(OLD_RE.search, around)):
        return True
    level = 7
    for at, depth, title in reversed(headings):
        if at <= number and depth < level:
            level = depth
            if OLD_HEADING_RE.search(title):
                return True
    return False


def _document_lines(
    scan: dict[str, Any], state: State, places: list[Place]
) -> Iterator[tuple[Place, Line]]:
    """These lines of documents, taken apart, without those about something old."""
    documents: dict[str, list[str]] = {place.path: [] for place in places}
    exact = [f":(literal){path}" for path in documents]
    for path, number, text in state.grep([""], exact, new=False) or []:
        lines = documents[path]
        lines += [""] * (number - 1 - len(lines)) + [text]
    blocks = {path: _code_blocks(scan, path, ls) for path, ls in documents.items()}
    headings = {  # once for each document, because many lines can name something
        path: scan["_headings"](scan["_without_code"]("\n".join(ls)))
        for path, ls in documents.items()
    }
    for place in places:
        lines, number = documents[place.path], place.line
        if number > len(lines) or _is_about_old(lines, headings[place.path], number):
            continue
        folder, text = dirname(place.path), place.text
        if number in blocks[place.path]:
            before, at = "", number - 2
            while at >= 0 and lines[at].endswith("\\"):
                before, at = f"{lines[at][:-1]} {before}", at - 1
            yield place, Line(folder, text, [text], "", before)
        else:
            code = [match[2] or match[3] for match in CODE_RE.finditer(text)]
            yield place, Line(folder, text, code, CODE_RE.sub("", text))


def _stale_places(
    scan: dict[str, Any], state: State
) -> tuple[dict[tuple[str, Name], list[int]], dict[str, str]]:
    """Where the documentation names what the change removed: the lines for each document
    and name. The second value has the new names of what was renamed."""
    moved, hunks = _diff(state, OTHER_PATHS)
    moved_documents, written = _diff(state, DOC_PATHS)
    paths = _gone_paths(state, moved | moved_documents)
    gone = Gone(paths, _gone_names(scan, hunks))
    if not gone.paths and not gone.names:
        return {}, {}
    # What this change itself writes about it is meant.
    new = {
        (hunk.path, hunk.start + n) for hunk in written for n in range(len(hunk.added))
    }
    places = [
        place
        for place in state.grep(_words(gone), DOC_PATHS, new=False) or []
        if (place.path, place.line) not in new
        and _is_current(scan, place.path)
        and _named(
            Line(dirname(place.path), place.text, [place.text], place.text), gone
        )
    ][:MAX_LINES]
    if not places:
        return {}, {}
    own = _own_programs(scan, state)
    found: dict[tuple[str, Name], list[int]] = {}
    for place, line in _document_lines(scan, state, places):
        for name in sorted(_named(line, gone, own)):
            found.setdefault((place.path, name), []).append(place.line)
    named = {name for _, name in found}
    there = _still_there(state, {name for name in named if name.kind != "path"})
    ignored = _ignored(state, [name.text for name in named if name.kind == "path"])
    there |= {Name("path", path) for path in ignored}
    return {key: at for key, at in found.items() if key[1] not in there}, paths


def _stale_documents(scan: dict[str, Any], state: State) -> list[Item]:
    if _git(state.root, "rev-parse", "-q", "--verify", "MERGE_HEAD"):
        return []  # nearly all of it is the work of others
    found, paths = _stale_places(scan, state)
    items = []
    for (document, name), at in found.items():
        kind = "" if name.kind == "path" else f"the {name.kind} "
        new = f" (now {paths[name.text]})" if paths.get(name.text) else ""
        items.append(
            _item(
                f"{_where(document, at)} still names {kind}{name.text}, which this change "
                f"removed{new}: correct it, or close a criterion whose evidence names "
                "both and the reason",
                document,
                name.text,
            )
        )
    return items


# --- The project before and now ----------------------------------------------------------

# What a repository has before somebody works in it.
STARTER_RE = re.compile(
    r"\..*|(?:readme|licen[cs]e|copying|notice|contributing|code_of_conduct|security"
    r"|changelog|agents|claude|environment|tasks)(?:[-.].*)?",
    re.I,
)


def _look(scan: dict[str, Any], state: State) -> dict[str, Any]:
    """The project as it is now. Without new files that are not staged, if only those
    that are count; what the others say is read in the worktree."""
    root = state.root
    _, is_git = scan["find_root"](root)
    files, _ = scan["list_files"](root, is_git)
    if state.staged:
        index = state.files()
        files = [name for name in files if name.as_posix() in index]
    else:  # Git also lists the deleted ones
        files = [name for name in files if os.path.lexists(root / name)]
    found = scan["manifests"](root, files)
    hooks = scan["_hooks"](root)["enabled"] if is_git else []
    places = [*scan["ci_files"](root), *(hook["path"] for hook in hooks)]
    seen = scan["interfaces"](root, files, found)
    needs = {
        " or ".join(group): path for group, path in scan["_derived_tools"](root, found)
    }
    listed = scan["listed_tools"](root)
    rows = {row["tool"] for row in listed or ()}
    main = scan["_main_languages"](files, scan["LINTERS"])
    missing = scan["missing_checks"](root, files, found, places, seen)[0]
    linters = {f"linter for {language}" for language in main} - {*missing}
    unlisted = [need for need in needs if rows.isdisjoint(need.split(" or "))]
    return {
        "languages": dict(scan["_languages"](files)),
        "main_languages": main,
        "manifests": {item["kind"]: item["path"] for item in reversed(found)},
        "interfaces": seen,
        "missing_checks": missing,
        # A project without checks is only asked about them, by other scripts.
        "wants_checks": all(STARTER_RE.fullmatch(name.parts[0]) for name in files)
        or not all(scan["is_declined"](root, name) for name in linters),
        "tools": needs,
        "unlisted_tools": unlisted if listed is not None else [],
    }


def _where(path: str, lines: list[int]) -> str:
    more = f" and {len(lines) - MAX_PLACES} more" if len(lines) > MAX_PLACES else ""
    return f"{path}:{', '.join(map(str, lines[:MAX_PLACES]))}{more}"


def _item(message: str, *words: str) -> Item:
    """One finding, without characters that hide text or that no terminal can print."""
    shown = [
        "".join(c if c.isprintable() else "?" for c in t) for t in (message, *words)
    ]
    return shown[0], shown[1:]


def _was_wanted(before: dict[str, Any], check: str) -> bool:
    """Whether the project needed this check before."""
    kind, _, language = check.partition(" for ")
    if language:
        return language in before["main_languages"]
    if kind == "vulnerability scan":
        return bool(before["manifests"])
    interface = {"browser test": "web", "terminal test": "terminal"}.get(kind)
    return bool(
        before["main_languages"]
        if interface is None
        else interface in before["interfaces"]
    )


def _touched(state: State) -> set[str]:
    """The files of the uncommitted change."""
    cached = ["--cached"] if state.staged else []
    names = ("diff", "--name-only", "--no-renames", "-z")
    listed = _git(state.root, *names, *cached, "HEAD") or ""
    known = _git(state.root, "ls-tree", "-r", "-z", "--name-only", "HEAD") or ""
    return {*listed.split("\0"), *(state.files() - {*known.split("\0")})}


def _new_needs(
    scan: dict[str, Any], state: State, before: dict[str, Any], now: dict[str, Any]
) -> list[Item]:
    items = []
    touched = _touched(state)  # what others committed since then is not this change
    written = {scan["LANGUAGE_OF"].get(splitext(path)[1].lower()) for path in touched}
    for name in now["missing_checks"]:
        language = name.partition(" for ")[2]
        grew = now["languages"].get(language, 0) > before["languages"].get(language, 0)
        grew = grew and language in written
        if not language:
            grew = not touched.isdisjoint(now["manifests"].values())  # its packages
        if name in ("browser test", "terminal test"):
            grew |= any(scan["is_ui_file"](state.root, path) for path in touched)
        elif not language and name != "vulnerability scan":
            grew |= any(written)
        if name in before["missing_checks"]:
            continue
        # A language can also get a larger share because files of another one went.
        new = before["wants_checks"] and grew
        if new or _was_wanted(before, name):
            items.append(
                _item(
                    f"{name}: the project lacks it since this change. Add it and let the "
                    "project's check command run it. After a no from the user, add to "
                    f"{ENVIRONMENT_FILE}: Not wanted: {name}. Nobody can answer? Close a "
                    "criterion whose evidence names it and the reason",
                    name,
                )
            )
    for need in now["unlisted_tools"]:
        if need not in before["tools"] and now["tools"][need] in touched:
            tool, path = need.partition(" or ")[0], now["tools"][need]
            items.append(
                _item(
                    f"{path} needs {need}, which the Tools table of {ENVIRONMENT_FILE} "
                    "does not list: add a row, with the version n/a and the reason when "
                    "nobody has to install it",
                    "Tools table",
                    tool,
                )
            )
    return items


def _stack_of(scan: dict[str, Any], path: str) -> str:
    return (scan["_classify"](basename(path)) or ("", ""))[0]


def _gone_commands(
    scan: dict[str, Any], before: dict[str, Any], now: dict[str, Any]
) -> list[tuple[str, str]]:
    """What needs a language or lock file that is gone: a pattern, and what is gone."""
    here = set(now["languages"])
    left = {_stack_of(scan, path) for path in now["manifests"].values()}
    # A manifest can also be for the other language of its stack.
    used = {stack for stack in left if here.isdisjoint(STACKS.get(stack, ((), ""))[0])}
    stack_of = {name: stack for stack, (names, _) in STACKS.items() for name in names}
    found = []
    for language in before["languages"]:
        if language not in here and stack_of.get(language) not in used:
            checks = [scan["LINTERS"].get(language, ("", ""))[1]]
            checks.append(scan["TYPE_CHECKERS"].get(language, ""))
            # A shell script often has no suffix, so nobody can say that there is none.
            if language != "Shell":
                found += [(f"(?i:{check})", language) for check in checks if check]
    locks = {
        _stack_of(scan, p) for kind, p in now["manifests"].items() if kind in LOCKED
    }
    for kind, path in before["manifests"].items():
        stack = _stack_of(scan, path)
        if stack in STACKS and stack not in left and here.isdisjoint(STACKS[stack][0]):
            found.append((STACKS[stack][1], path))
        elif kind in LOCKED and kind not in now["manifests"] and stack in locks:
            found.append((LOCKED[kind], path))
    return list(dict.fromkeys(found))


def _check_places(scan: dict[str, Any], state: State) -> list[Place]:
    """The lines of the scripts, hooks and CI files of the project."""
    ci = set(scan["ci_files"](state.root))
    folders = scan["CHECK_DIRS"] | set(scan["HOOK_FOLDERS"])
    paths = [
        path
        for path in sorted(state.files())
        if (
            path in ci
            or CALLS_RE.fullmatch(basename(path))
            or scan["CHECK_FILE_RE"].fullmatch(basename(path))
            or not folders.isdisjoint(path.split("/")[:-1])
        )
        and not _is_document(path)
        and _is_own_file(scan, path)
        # Of this setup, and it names the package managers of all languages.
        and basename(path) != "supply_chain.py"
    ][: scan["MAX_CHECK_FILES"]]
    exact = [f":(literal){path}" for path in paths]
    places = (state.grep([""], exact) or []) if exact else []
    # Every new clone runs this one.
    once = state.grep(["Once after cloning"], [f":(literal){ENVIRONMENT_FILE}"])
    return places + (once or [])


def _linter_settings(scan: dict[str, Any], here: set[str]) -> dict[str, str]:
    """The settings files of linters that are for one language only, with it."""
    of_linter = {
        language: re.compile(rf"\.?(?:{pattern})\b", re.I)
        for language, (_, pattern) in scan["LINTERS"].items()
        if language != "Shell"  # often without a suffix
    }
    found = {}
    for path in sorted(here):
        name = basename(path)
        names = [language for language, regex in of_linter.items() if regex.match(name)]
        if len(names) == 1 and "biome" not in name:  # also for JSON and CSS
            found[path] = names[0]
    return found


def _languages_left(scan: dict[str, Any], state: State, files: set[str]) -> set[str]:
    """The languages of these files, also of notebooks and scripts without a suffix."""
    left = {scan["LANGUAGE_OF"].get(splitext(path)[1]) for path in files}
    if any(path.endswith(".ipynb") for path in files):
        left.add("Python")
    for place in state.grep(["#!"], ["."]) or []:
        if place.line == 1 and not splitext(place.path)[1]:
            left |= {k for k, v in INTERPRETERS.items() if re.search(v, place.text)}
    return left


def _leftovers(
    scan: dict[str, Any], state: State, before: dict[str, Any], now: dict[str, Any]
) -> list[Item]:
    """What a language, manifest or lock file that is gone leaves behind."""
    # What others removed, and committed since then, is not of this change.
    touched, here = _touched(state), state.files()
    if not state.staged:
        here = {path for path in here if os.path.lexists(state.root / path)}
    removed = {scan["LANGUAGE_OF"].get(splitext(path)[1]) for path in touched - here}
    settings = _linter_settings(scan, here)
    if removed - {None}:
        files = here - settings.keys() - {"scripts/supply_chain.py"}
        removed -= _languages_left(scan, state, files)
    commands = [
        (pattern, what)
        for pattern, what in _gone_commands(scan, before, now)
        if what in removed | touched
    ]
    listed = {
        row["tool"]: row["version"] for row in scan["listed_tools"](state.root) or ()
    }
    needed = {tool for need in now["tools"] for tool in need.split(" or ")}
    lost = {
        tool: path
        for need, path in before["tools"].items()
        for tool in need.split(" or ")
        if tool not in needed and listed.get(tool, "n/a").lower() != "n/a"
        if path in touched
    }
    items = [
        _item(
            f"{path} is only for {language}, which this change removed: remove it, with "
            "its package and the commands that run it, or close a criterion whose "
            "evidence names both and the reason",
            path,
            language,
        )
        for path, language in settings.items()
        if language in removed and _is_own_file(scan, path)
    ]
    if not commands and not lost:
        return items
    places = _check_places(scan, state)
    places = [place for place in places if not COMMENT_RE.match(place.text)]
    kept = ["biome"]  # also for JSON and CSS
    kept += [
        scan["LINTERS"][language][1]
        for language in now["languages"]
        if language in scan["LINTERS"]
    ]
    still = re.compile(rf"(?<![\w-])(?:{'|'.join(kept)})(?![\w-])", re.I)
    found: dict[tuple[str, str], tuple[str, list[int]]] = {}
    for pattern, what in commands:
        regex = re.compile(rf"(?<![\w.-])(?:{pattern})(?![\w-])")
        for place in places:
            for match in regex.finditer(place.text):
                if not still.fullmatch(match[0]):
                    _, at = found.setdefault((place.path, match[0]), (what, []))
                    at += [] if place.line in at else [place.line]
    items += [
        _item(
            f"{_where(path, at)} still has {name}, but this change removed {what}: take "
            "it out, or close a criterion whose evidence names both and the reason",
            path,
            name,
        )
        for (path, name), (what, at) in found.items()
    ]
    languages = set(now["languages"])
    for tool, path in lost.items():
        runs = STACKS.get(_stack_of(scan, path), (set(), ""))[0]
        used = re.compile(rf"(?<![\w-]){re.escape(tool)}(?![\w-])")
        if tool in RUNTIMES and not languages.isdisjoint(runs):
            continue
        if any(used.search(place.text) for place in places):
            continue  # then this is what has to go first
        items.append(
            _item(
                f"the Tools table of {ENVIRONMENT_FILE} still lists {tool}, which only "
                f"{path} needed: remove the row, or close a criterion whose evidence names the "
                f"Tools table and {tool} with the reason",
                "Tools table",
                tool,
            )
        )
    return items


# --- For contract.py and next_step.py ------------------------------------------------------


def snapshot(root: Path) -> dict[str, Any]:
    """JSON data about the project now, for the `before` of a later `gaps`."""
    return _look(runpy.run_path(str(SCAN_SCRIPT)), State(root, False))


def gaps(root: Path, staged: bool, before: dict[str, Any] | None) -> list[Item]:
    """What the uncommitted change leaves behind: messages, each with the words that a
    criterion has to name to settle it. With `staged` only the index counts. Without
    `before`, only the documentation is compared."""
    scan = runpy.run_path(str(SCAN_SCRIPT))
    state = State(root, staged)
    items: list[Item] = []
    # In a merge nearly all of it is the work of others.
    merging = _git(root, "rev-parse", "-q", "--verify", "MERGE_HEAD")
    now = _look(scan, state) if before and not merging else {}
    if now and before and before.keys() >= now.keys():  # it is from this version
        items += _new_needs(scan, state, before, now)
        items += _leftovers(scan, state, before, now)
    items += _stale_documents(scan, state)
    return items


def mentions(root: Path, paths: list[str]) -> list[str]:
    """Where the documentation names one of these files: `docs/setup.md:12 (run.py)`.

    Once for each document and file. A document itself is left out, because a link to it
    stays right when it changes.
    """
    scan = runpy.run_path(str(SCAN_SCRIPT))
    state = State(root, False)
    wanted = [path for path in paths if not _is_document(path)][:MAX_NAMES]
    if not wanted:
        return []
    count = Counter(basename(path) for path in state.files() | set(wanted))
    only = {
        basename(path): path
        for path in wanted
        if count[basename(path)] == 1 and not COMMON_NAME_RE.fullmatch(basename(path))
    }
    found: dict[str, None] = {}
    exact: dict[str, None] = {}
    seen = set()
    for place in state.grep(map(basename, wanted), DOC_PATHS) or []:
        if not _is_current(scan, place.path):
            continue
        line = Line(dirname(place.path), place.text, [place.text], "")
        named = _paths_in(line, wanted)
        by_name = {basename(word.rstrip("/")) for word in WORD_RE.findall(place.text)}
        by_name = {only[name] for name in by_name & only.keys()}
        for path in sorted(named | by_name):
            if (place.path, path) not in seen:
                seen.add((place.path, path))
                shown = _item(f"{place.path}:{place.line} ({path})")[0]
                (exact if path in named else found)[shown] = None
    return [*exact, *found]
