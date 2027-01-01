#!/usr/bin/env python3
"""Keep a task's done-contract: acceptance criteria and their evidence.

Stdlib only. A contract is a JSON file committed with the work under
<repo>/.prime/agent/contracts/<YYYY-MM-DD>-<slug>.json. `report` is the single
check of "done": it passes only when every criterion is passed or n/a and every
part of the request has a criterion. `new` also adds a criterion for each
documentation source that the project-docs skill finds, one for the checks that
repo_scan.py finds and one for a missing ENVIRONMENT.md. `run` executes a check and
stores its result; `set` takes evidence that was seen by hand. What it needs to repeat
a check, and to notice that files changed since, stays in the Git directory and is never
committed; so does the whole output of each run, whose file the evidence names. After a
change, next_step.py adds the next step of the task to the output.

A criterion with "after": "commit" is one that only a step after the commit can prove,
such as a release, the hosted CI run of the pushed commit or a mirror. It stays
open past the commit: `report --staged`, which commit_guard.py runs before the commit,
passes without it, and next_step.py leads to it after the push.

Two rules look at the uncommitted change itself, so that nobody has to remember them:
a changed interface needs a look (`set --seen`), and project_drift.py names what the
change leaves behind.

A passed run counts only until a file that it reads changes; `run --reads` names those
files. `edit` changes a criterion, which then needs its run again. `list`, `prune` and
repo_scan.py call a contract done when its report passes; one that is committed and
unchanged is judged at its commit, without the uncommitted work.

The only subprocesses are `git` and, for `run`, the given command. The other
scripts of this setup (next_step.py, repo_scan.py, project_drift.py,
hosted_ci.py, docs_sources.py) are loaded in-process with runpy. Nothing else
here uses the network.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import io
import json
import os
import re
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager, redirect_stderr, redirect_stdout, suppress
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from functools import cache
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

CONTRACTS_DIR = ".prime/agent/contracts"
VERSIONS = (1, 2)  # 2 adds the plan: request, out_of_scope, decisions, for, check
STATUSES = ("pending", "passed", "failed", "blocked", "unknown", "n/a")
DONE_STATUSES = ("passed", "n/a")
# A gap that waits for the user must not come back, so a blocked criterion settles it too.
SETTLED = (*DONE_STATUSES, "blocked")
AFTER_COMMIT = "commit"  # the value of "after": proven only after the commit
TEXT_MAX = 300
SLUG_MAX = 64
ABANDONED_AFTER = timedelta(days=14)
SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
FILE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})-([a-z0-9]+(?:-[a-z0-9]+)*)\.json")
ISSUE_REF_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[1-9][0-9]*")
# Surrogates stand for bytes that are not UTF-8; they cannot be stored or printed.
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
PATH_START = r"(?:(?<![\w.~-])|(?<=[\s'\"]-\w))"  # also directly after -I or -L
# A placeholder or a number instead of a name is a web route: /Users/{id}/avatar.
HOME_RE = re.compile(
    PATH_START + r"(?:/(?:home|Users)/(?![{:<]|\d+/)[^/\s]+/|/root/)"
    r"|[A-Za-z]:\\(?i:users)\\[^\\\s]*"
)
ROUTE_RE = re.compile(r"\b(?:GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS)\s+/\S*")
# A path on another computer, as in user@host:/srv/app, but not one of a list a:/b.
HOST_PATH_RE = re.compile(r"(?<![\w./@-])(?:[\w.-]+@)?\w[\w.-]*:/(?!/)\S*")
VALUE = r"[^\s\"'`<>(){}\[\]/\\|;,&]"  # a character of a password
# Contracts are committed and pushed, so text with a secret is refused. IDs, names,
# addresses and paths are allowed.
SECRET_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY"
    r"|\b(?:gh[oprsu]_|github_pat_|glpat-|sk-|hf_)[A-Za-z0-9_-]{20,}"
    r"|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\bAIza[A-Za-z0-9_-]{30,}"
    r"|\bnpm_[A-Za-z0-9]{36}|\bpypi-[A-Za-z0-9_-]{40,}|\bxox[a-z]-[A-Za-z0-9-]{10,}"
    r"|\beyJ[A-Za-z0-9_-]{8,}\.eyJ"
    # The password can also be a variable: name:$PASSWORD@host.
    r"|://[^/\s:@]*:(?!\$[\w({]|\{\w)[^/\s@]+@"
    # The signature of an address that gives access, such as a SAS.
    r"|[?&;](?i:sig|[\w-]*signature)=(?=[^\s&]*[0-9])[\w%+/=.~-]{20,}"
    # NAME=value and "name": "value", also with escaped quotes.
    r"|(?i:password|passwd|secret|token"
    r"|(?:api|access|private|secret|account|subscription)[_-]?key)"
    r"[\\\"']*\s*[=:]\s*[\\\"']*"
    r"(?:(?=[A-Za-z+_=-]*[0-9])(?=[0-9+_=-]*[A-Za-z])[A-Za-z0-9+_=-]{12,}"
    # Base64 can contain a slash; a path hardly ever looks like this.
    r"|(?=[^\s0-9]*[0-9])(?=[^\sa-z]*[a-z])(?=[^\sA-Z]*[A-Z])[A-Za-z0-9+/]{30,})"
    # A password with a special character, but no mail address, @file.txt or variable.
    r"|(?i:password|passwd|pwd|sshpass|secret(?:[_-]?key)?)[\\\"']*\s*[=:]\s*[\\\"']*"
    r"(?![$%]|[\w.+-]*@(?:[\w-]+\.)+[A-Za-z]{2,}(?![^\s\"',;)]))"
    rf"(?={VALUE}*?[0-9])(?={VALUE}*?[A-Za-z])(?={VALUE}*?[!#@$%^~]){VALUE}{{8,}}"
    r"|(?i:authorization[\\\"']*\s*[=:]\s*[\\\"']*(?:bearer|token|basic))\s+"
    r"(?=[^\s0-9=]*[0-9=])[\w+/.=~-]{12,}"
    # curl -u name:password
    r"|(?<!\S)(?:-[A-Za-z]*u|--user)[\s=]*[\\\"']*[^\s:\"']+:"
    r"(?=[^\s0-9]*[0-9])(?=[^\sA-Za-z]*[A-Za-z])[^\s\"'$]{8,}"
)
# Here a password is likely but not sure: -p is also a port, and a test database can
# have a harmless one. So such a command runs, but is not shown in full.
PASSWORD_RE = re.compile(
    r"(?:--pass(?:word|wd)?[=\s]+|(?i:password|passwd|_pwd|sshpass)="
    r"|\b(?:mysql|mariadb|mongo|sqlcmd|bcp|sshpass|(?:az|docker|podman) login)"
    r".*\s-[pP]\s*)[\\\"']*"
    r"(?![\\\"'$`<{-]|(?:[\d.]+:)*\d{1,5}(?:\s|$))\S",
    re.DOTALL,
)
REQUIRED_KEYS = ("version", "title", "created", "criteria")
OPTIONAL_KEYS = ("issue",)
CRITERION_KEYS = ("id", "text", "status", "evidence")
PLAN_LISTS = {
    "request": "request part",
    "out_of_scope": "out of scope item",
    "decisions": "decision",
}
PLAN_KEYS = ("for", "text", "check")  # of a criterion in a plan
PLAN_FORM = (
    '{"title": "...", "request": ["part 1"], "out_of_scope": [], "decisions": [], '
    '"criteria": [{"for": "r1", "text": "...", "check": "..."}]}'
)
PART_RE = re.compile(r"r([1-9][0-9]{0,3})")
FOR_WORDS = ("docs", "risk", "gate", "environment")
DOCS_SCRIPT = Path(__file__).resolve().parents[1] / "project-docs" / "docs_sources.py"
DOCS_CRITERION = (
    'follows documentation source "{}" (evidence: pages read with revision or date '
    "and the rules applied, or why none applies)"
)
DOCS_CONFIG_CRITERION = (
    "documentation source configuration is valid and its rules are followed"
)
SCAN_SCRIPT = Path(__file__).resolve().parent / "repo_scan.py"
GATE_CRITERION = (
    "the project's own checks pass (found: {}; run those that the project requires; "
    "leave out and name tests that failed before)"
)
ENVIRONMENT_FILE = "ENVIRONMENT.md"
DOC_SUFFIXES = {".md", ".markdown", ".rst", ".adoc"}
AGENT_NAMES = {"AGENTS.md", "CLAUDE.md", "SKILL.md"}
ENVIRONMENT_CRITERION = (
    f"{ENVIRONMENT_FILE} describes where the project runs, as ENGINEERING.md says "
    "(n/a with the reason when this repository must not get one)"
)
# In a new project and a takeover, which also get an AGENTS.md that points there.
ENVIRONMENT_AGENTS_CRITERION = ENVIRONMENT_CRITERION.replace(
    " (n/a",
    ", and an AGENTS.md, where there is one, starts with a line that sends agents "
    "there (n/a",
)
CHECK_NAME_RE = re.compile(
    r"(?:^|[-_.:/])(?:tests?|checks?|ci|verify|lint|gate|type-?check)(?:$|[-_.:/])",
    re.I,
)
NOT_CHECK_RE = re.compile(r"(?:^|[-_.:/])(?:watch|fix)(?:$|[-_.:/])", re.I)
# Names come from the repository, so only plain ones get into a contract.
PLAIN_NAME_RE = re.compile(r"[\w@+.:/-]{1,80}")
# A check with only these words and names of files is the review itself. Any other word
# can make it a real check, such as one of the review form of a shop.
REVIEW_WORDS = {"review", "reviews", "reviewed", "reviewer", "reviewers"}
WORDS_AROUND_REVIEW = set(
    "a agent all an and another approval approved approves at by change changes check "
    "checked checks code diff file files final from independent is it look looks manual "
    "of other passed passes peer qa read reads second separate subagent the this verdict "
    "with".split()
)
# What `report` asks for in a new project, a takeover or after a change of packages.
CHECK_CRITERION = "the project's check command passes with --full"
PROOF_CRITERION = "pipeline.py prove says that the checks stop every planted mistake"
PACKAGES_CRITERION = "supply_chain.py --worktree finds nothing in the changed packages"
# What `new` adds in a takeover, and the only command that proves it.
TAKEOVER_CRITERION = "repo_scan.py --takeover names nothing that has another form"
TAKEOVER_SCAN = "python3 ~/.prime/agent/skills/agentic-code-qa/repo_scan.py --takeover"
# With `Wanted: hosted CI`, the run on GitHub replaces the local full check before a push.
HOSTED_CRITERION = "the hosted CI run of the pushed commit passes"
HOSTED_SCRIPT = (
    Path(__file__).resolve().parents[1] / "version-control-workflows" / "hosted_ci.py"
)
HOSTED_WAIT = (
    "python3 ~/.prime/agent/skills/version-control-workflows/hosted_ci.py wait {}"
)
TAKEOVER_RE = re.compile(r"repo_scan\.py\S*\s+--takeover\b")
# How a task is called that is a takeover, when its plan does not say so. Only clear
# words: another task must not lose the checks of its project, and "account takeover",
# "take over the project settings" or "use Prime Agent to fix it" are other tasks.
_ENDS = (
    r"(?= ?$| ?[^\w' ]| (?:and|as|by|completely|for|from|fully|here|in|into|now|ready|so"
    r"|to|using|with)\b)"
)
_PROJECT = (
    r"(?:(?:current|entire|existing|legacy|my|of|old|our|the|this|whole|your) )*"
    rf"(?:project|repo|repository|code ?base){_ENDS}"
)
TAKEOVER_TASK_RE = re.compile(
    rf"^(?:the )?takeover$|\btakeover (?:of )?{_PROJECT}"
    rf"|\b(?:project|repo|repository|code ?base) takeover{_ENDS}"
    rf"|\b(?:take|taking|took) ?over {_PROJECT}|\btake (?:this|the|our|my) "
    rf"(?:project|repo|repository|code ?base) over{_ENDS}"
    r"|\b(?:adapt|align|change|clean up|convert|make|migrate|move|port|prepare|switch"
    rf"|transform) (?:{_PROJECT}.{{0,80}}|(?:(?:it|everything|this) )?(?:for|to|with) )"
    rf"\bprime agent{_ENDS}"
    rf"|\b(?:adopt|introduce|set up|start using|use) prime agent (?:here\b|(?:for|in|on"
    rf"|with) {_PROJECT})",
    re.IGNORECASE,
)
# Words before it that turn it around: "do not convert ...", "document how to use ...".
NO_TAKEOVER_RE = re.compile(
    r"\b(?:against|describe|document|don't|explain|never|no|not|prevent)\b",
    re.IGNORECASE,
)
PACKAGES_RE = re.compile(
    rf"supply_chain\.py\S*\s+--worktree\b|{re.escape(PACKAGES_CRITERION)}"
)
DATED_SLUG_RE = re.compile(r"\d{4}-\d\d-\d\d-(?=.)")
CHECK_SCRIPT_RE = re.compile(r"scripts/check\b")  # the command for all checks
# A request part of only these words asks for a commit, push or merge.
VERSION_CONTROL_WORDS = set(
    "commit commits push merge it them this that these the all everything change changes "
    "work and then to into on in onto with a message origin upstream remote main master "
    "branch please also afterwards when done finished ready after once you your my our "
    "is are be github gitlab bitbucket codeberg repository repo pr mr pull request for "
    "review".split()
)
# How a line that is only a comment starts, by file type. In CSS, `#` starts a rule.
COMMENT_MARKS = dict.fromkeys((".py", ".sh", ".rb", ".yaml", ".yml", ".toml"), "#")
COMMENT_MARKS[".css"] = r"/\*"
COMMENT_MARKS |= dict.fromkeys((".scss", ".less"), r"/\*|//")
COMMENT_MARKS |= dict.fromkeys(
    (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"), r"//|/\*|\{/\*"
)
COMMENT_MARKS |= dict.fromkeys((".html", ".htm", ".vue", ".svelte"), "<!--")
# Manifests whose change can be only of the project itself, and what then changed.
PACKAGE_DATA = ("package.json", "composer.json", "pyproject.toml", "Cargo.toml")
NOT_PACKAGES = ("version", "scripts", "description", "keywords", "authors", "author")
PROOF_TEXTS = (PROOF_CRITERION, PACKAGES_CRITERION)
# `new` adds the other criteria itself, so they do not show that the request is met.
DOCS_TEXTS = (DOCS_CRITERION.partition("{")[0], DOCS_CONFIG_CRITERION)
AUTOMATIC_TEXTS = (
    *DOCS_TEXTS,
    GATE_CRITERION.partition("{")[0],
    ENVIRONMENT_CRITERION,
    ENVIRONMENT_AGENTS_CRITERION,
    TAKEOVER_CRITERION,
    CHECK_CRITERION,
    PROOF_CRITERION,
    PACKAGES_CRITERION,
    HOSTED_CRITERION,
)
DRIFT_SCRIPT = Path(__file__).resolve().parent / "project_drift.py"
CHAIN_FILE = "scripts/supply_chain.py"  # where setup puts its scan, as in repo_scan.py
# The files that say which checks a project has: its check command, the hook, the scan
# of this setup, and ENVIRONMENT.md with what the user did not want.
SETTINGS_RE = re.compile(
    r"ENVIRONMENT\.md|scripts/(?:check[^/]*|ci|supply_chain\.py)|\.githooks/[^/]+"
)
CHECKED_STAMP = ".checked"  # what `library.py check` writes beside a saved script
UI_CHECK = "interface check"  # "Not wanted: interface check" switches the rule off
NOTHING_SEEN = "none"  # of --seen: a change that nobody can see, or no way to look
PICTURES = {
    "PNG": rb"\x89PNG\r\n\x1a\n",
    "JPEG": rb"\xff\xd8\xff",
    "GIF": rb"GIF8[79]a",
    "WebP": rb"RIFF.{4}WEBP",
}
# A text with such a name is no picture and no screen of a terminal either.
PICTURE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".pdf"}
PICTURE_MB = 20  # what `attach_image` of Prime Agent takes
# A model rarely asks for the next step by itself, so every result ends with it, or
# at least with this pointer.
NEXT_SCRIPT = Path(__file__).resolve().parent / "next_step.py"
ENDINGS = ("finish", "commit", "push")
NEXT_STEP = (
    "For the next step, run: python3 ~/.prime/agent/skills/agentic-code-qa/"
    "next_step.py --contract {}"
)
RUNS_DIR = "prime-agent-contract"  # in the Git directory
STATED_DIR = "prime-agent-stated"  # there too: the files when `set` said passed
NEXT_DIR = "prime-agent-next"  # there too: what next_step.py remembers
SEEN_DIR = "prime-agent-seen"  # there too: the looks at the interface, `set --seen`
OUTPUT_DIR = "prime-agent-output"  # there too: the whole output of each run
UNKNOWN_FILES = "(unknown, the tested commit is gone)"
STATED_KEYS = {"evidence", "head", "files"}
LOOK_KEYS = {"criteria", "files", "pictures"}
RUN_KEYS = {*STATED_KEYS, "argv", "folder", "exit", "time", "wrote", "path_hash"}
# Of a run, when given: the files that the check reads (globs), how long it took, and
# the other files that changed while it ran, as they were after it.
RUN_EXTRA_KEYS = {"reads", "seconds", "changed"}
# A check that takes this long runs once after the review, when nothing changes any more.
SLOW_SECONDS = 60
# The contract of `run`, for the command that it starts.
CONTRACT_ENV = "PRIME_AGENT_CONTRACT"
LIST_GAPS = 5  # of a contract in `list`
UNNOTICED = (
    "warning: the result is in the contract, but later changes to the tested files "
    "will not be noticed: {}"
)
CHANGED_MEANWHILE = (
    "warning: {} changed while the check of {} ran, so its result does not count for "
    "the files as they are now: repeat it, and change nothing while it runs"
)
SHOWN_COMMAND_MAX = 180
SHOWN_FOLDER_MAX = 60
SHOWN_PATH_MAX = 40
SHELLS = {"sh", "bash", "dash", "zsh", "ksh"}
# What can stand before a script that it starts, unlike `shellcheck` or `bash -n`.
STARTS_A_SCRIPT = set(
    "env sh bash dash zsh ksh python node pwsh time timeout pipefail -c -e -u -x -eu "
    "-ex -lc -ec -euc -euo -B -I -NoProfile -File".split()
) | {""}
SETS_PATH_RE = re.compile(r"(?:^|(?<=[\s;&|(]))PATH=")
# What always ends with exit code 0, and what only passes on or cuts what it reads.
ALWAYS_PASSES = {"true", ":", "echo"}
FAILING_CHECK = (
    "Run a command that fails when the criterion is not met. Can no command show it? "
    "Then use `set` with what you saw."
)
FILTERS = set(
    "cat column cut fold head less more nl sed sort tail tac tee tr uniq wc".split()
)
# Two of them can also check something: `sort -c`, `sed '/FAILED/q1'`.
CHECKING_FILTER_RE = re.compile(
    r"\bsort\b[^|]*\s(?:-\w*[cC]\b|--check)|\bsed\b[^|]*[qQ] *[1-9]"
)
QUOTED_RE = re.compile(r"""\\.|'[^']*'|"(?:\\.|[^"\\])*"|`[^`]*`""", re.S)
# Not what a task is about: v1, 2, rc3, 2026, and the number of an issue: fix-1234.
NUMBER_WORDS_RE = re.compile(
    r"\b[a-z]+-(?!20\d\d)\d{3,}(?=-|$)|(?:^|(?<=-))(?:v|rc|q)?\d+(?=-|$)"
)
TASKS_KEPT = timedelta(days=365)
SIMILAR_SHOWN = 3
GAPS_SHOWN = 20
RUN_EVIDENCE_RE = re.compile(
    r"`.+`(?: in .+)?: exit 0, [\d-]{10} [\d:]{8}(?:; whole output: .+)?"
)
OUTPUT_LINES = 40
OUTPUT_BYTES = 64_000
NAMES_SHOWN = 5
MORE_CHECKS_SHOWN = 40
# Not worth hashing or staging when a repository forgot to ignore them.
GENERATED_DIRS = {"__pycache__", "node_modules", ".venv", "venv"}
# With log.showSignature, `git log` prints more than the asked format.
GIT = ("git", "--no-pager", "-c", "core.fsmonitor=false")
GIT += ("-c", "log.showSignature=false")

# What the Git state says stays the same while one command reads it, except that
# a check of `run` may change the project files: it forgets the cache when it ends.
_CACHE: dict[Any, Any] | None = None
# The tree of a commit never changes, so it is kept for the life of the process.
_COMMIT_TREES: dict[tuple[str, str, str], dict[str, str]] = {}


@contextmanager
def _stable_reads() -> Generator[None, None, None]:
    global _CACHE
    if _CACHE is not None:
        yield
        return
    _CACHE = {}
    try:
        yield
    finally:
        _CACHE = None


def _forget_reads() -> None:
    if _CACHE is not None:
        _CACHE.clear()


def _remember(key: Any, compute: Callable[[], Any]) -> Any:
    if _CACHE is None:
        return compute()
    if key not in _CACHE:
        _CACHE[key] = compute()
    return _CACHE[key]


class ContractError(Exception):
    pass


@dataclass
class Repo:
    root: Path
    is_git: bool
    # While a committed contract is judged at its commit: a folder with the files of that
    # commit that name the project's checks. The uncommitted work is no matter there.
    at_commit: Path | None = None

    @property
    def contracts_dir(self) -> Path:
        return self.root / CONTRACTS_DIR

    @property
    def settings(self) -> Path:
        """Where the files are that say which checks the project has."""
        return self.at_commit or self.root


@dataclass
class Result:
    code: int
    data: dict[str, Any]
    text: str
    warnings: list[str] = field(default_factory=list)


@dataclass
class Job:
    """A command and the criteria that its result proves."""

    ids: list[str]
    argv: list[str]
    folder: str  # relative to the repository root
    path_hash: str = ""  # of PATH when given or last passed; empty means now
    reads: list[str] = field(default_factory=list)  # globs; empty means any file


@dataclass
class Changes:
    """What differs from HEAD, without the contracts."""

    head: str | None
    staged: dict[str, str | None]  # blob ID in the index, None when deleted
    unstaged: set[str]  # the working tree differs from the index, or untracked
    untracked: set[str]


def _git(
    cwd: Path, *args: str, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(  # noqa: S603 - fixed git command, no shell
            [*GIT, *args],
            cwd=cwd,
            env=dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1"),
            input=stdin and stdin.encode("utf-8", "surrogateescape"),
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise ContractError(f"cannot run git: {exc}") from exc
    # Not in text mode, which would change a carriage return in a file name.
    out, err = (
        s.decode("utf-8", "surrogateescape") for s in (proc.stdout, proc.stderr)
    )
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def find_repo(start: str | Path | None = None) -> Repo:
    """Return the Git toplevel of start (default cwd), or start itself."""
    base = Path.cwd() if start is None else Path(start)
    if not base.is_dir():
        raise ContractError(f"not a directory: {base}")

    def find() -> Repo:
        try:
            proc = _git(base, "rev-parse", "--show-toplevel")
        except ContractError:
            return Repo(base.resolve(), False)
        if proc.returncode != 0 or not proc.stdout.strip():
            return Repo(base.resolve(), False)
        return Repo(Path(proc.stdout.rstrip("\n")).resolve(), True)

    return _remember(("find_repo", str(base)), find)


def names_home_folder(text: str) -> bool:
    """Whether text names a home folder, for library.py: a script for all projects
    must not depend on one. `GET /home/feed/` is a web route."""
    home = str(Path.home())
    return (home not in ("", "/") and home in text) or bool(
        HOME_RE.search(ROUTE_RE.sub(" ", text))
    )


def validate_text(value: str, what: str) -> str:
    """Return stripped, short, single-line text without secrets."""
    text = value.strip()
    if not text:
        raise ContractError(f"{what} must not be empty")
    if len(text) > TEXT_MAX:
        raise ContractError(
            f"{what} is {len(text)} characters; keep it to {TEXT_MAX} or fewer "
            "(a short summary, not raw tool output)"
        )
    if CONTROL_RE.search(text):
        raise ContractError(f"{what} must be a single line without control characters")
    if SECRET_RE.search(text):
        raise ContractError(
            f"{what} looks like it contains a secret; describe the result without it"
        )
    return text


def portable(repo: Repo, text: str, folder: str = ".", by_hand: bool = False) -> str:
    """Write the repository as seen from `folder`, "." for its root, and the home folder
    of this computer as "~", because these paths work nowhere else. A web route such as
    GET /app/x and a path after "host:" stay, and in text given by hand everything that
    may be something else."""
    home = Path.home()
    here = "/".join(".." for _ in PurePosixPath(folder).parts) or "."
    for place, short in ((repo.root, here), (home, "~"), (home.resolve(), "~")):

        def shorten(match: re.Match[str]) -> str:
            if match["kept"] or (by_hand and not _is_place(place, match["rest"])):
                return match[0]
            return short + match["rest"]

        if place != Path("/"):
            text = re.sub(
                rf"(?P<kept>{ROUTE_RE.pattern}|{HOST_PATH_RE.pattern})"
                rf"|{PATH_START}{re.escape(str(place))}(?![\w.-])"
                r"(?P<rest>(?:/[^\s'\"`:,;()<>|]*)?)",
                shorten,
                text,
            )
    return text


def _is_place(folder: Path, rest: str) -> bool:
    """Whether text with this folder means it. /app alone is more likely a web route."""
    if rest.strip("/"):
        return os.path.exists(f"{folder}{rest.rstrip('.')}")
    return len(folder.parts) > 2


def given_text(repo: Repo, value: str, what: str) -> str:
    """Validate text that was given by hand, with paths that work elsewhere too."""
    return validate_text(portable(repo, value, by_hand=True), what)


def validate_slug(slug: str) -> str:
    if len(slug) > SLUG_MAX or SLUG_RE.fullmatch(slug) is None:
        raise ContractError(
            f"invalid slug {slug!r}: use lowercase letters, digits and single "
            f"hyphens, at most {SLUG_MAX} characters"
        )
    return slug


def validate_issue(value: str) -> str:
    """Accept owner/repo#n or an https URL without credentials."""
    issue = validate_text(value, "issue")
    if ISSUE_REF_RE.fullmatch(issue):
        return issue
    parts = urlsplit(issue)
    if (
        parts.scheme == "https"
        and parts.hostname
        and "@" not in parts.netloc
        and " " not in issue
    ):
        return issue
    raise ContractError(
        f"invalid issue {issue!r}: use owner/repo#n or an https URL without credentials"
    )


def parse_for(value: str, parts: int) -> list[str]:
    """Split a criterion's "r1, docs" and check that each request part exists."""
    names = [name.strip() for name in value.split(",")]
    for name in names:
        match = PART_RE.fullmatch(name)
        if match and not parts:
            raise ContractError(
                f"'for' names {name!r}, but the contract has no request parts yet; "
                'give them as "request" in the same plan'
            )
        if name not in FOR_WORDS and (match is None or int(match[1]) > parts):
            raise ContractError(
                f"'for' names {name!r}; use a comma-separated list of request parts "
                f"(there are {parts}: r1, r2, ...), {', '.join(FOR_WORDS)}"
            )
    return list(dict.fromkeys(names))


def _parse_plan_lists(data: dict[str, Any]) -> None:
    for key in PLAN_LISTS:
        items = data.get(key, [])
        if not isinstance(items, list) or not all(
            isinstance(item, str) and item.strip() for item in items
        ):
            raise ContractError(f"{key!r} must be an array of non-empty strings")


def parse_contract(data: Any) -> dict[str, Any]:
    """Validate decoded contract JSON and return it. Raises ContractError."""
    if not isinstance(data, dict):
        raise ContractError("contract must be a JSON object")
    if "version" in data and data["version"] not in VERSIONS:
        raise ContractError(f"unsupported version {data['version']!r}")
    planned = data.get("version") == 2
    allowed = {*REQUIRED_KEYS, *OPTIONAL_KEYS, *(PLAN_LISTS if planned else ())}
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ContractError(f"unknown key(s): {', '.join(unknown)}")
    missing = [key for key in REQUIRED_KEYS if key not in data]
    if missing:
        raise ContractError(f"missing key(s): {', '.join(missing)}")
    _parse_plan_lists(data)
    if not isinstance(data["title"], str) or not data["title"].strip():
        raise ContractError("'title' must be a non-empty string")
    created = data["created"]
    try:
        datetime.fromisoformat(created)
    except (TypeError, ValueError):
        raise ContractError("'created' must be an ISO 8601 timestamp") from None
    if "issue" in data:
        if not isinstance(data["issue"], str):
            raise ContractError("'issue' must be a string")
        validate_issue(data["issue"])
    criteria = data["criteria"]
    if not isinstance(criteria, list):
        raise ContractError("'criteria' must be an array")
    seen: set[str] = set()
    optional = {"for", "check", "after"} if planned else {"after"}
    for index, item in enumerate(criteria):
        label = f"criteria[{index}]"
        if not isinstance(item, dict) or set(item) - optional != set(CRITERION_KEYS):
            raise ContractError(
                f"{label} must be an object with keys {', '.join(CRITERION_KEYS)}"
                + (" and optionally for, check, after" if planned else "")
            )
        if not all(isinstance(value, str) for value in item.values()):
            raise ContractError(f"{label}: all values must be strings")
        if item.get("after", AFTER_COMMIT) != AFTER_COMMIT:
            raise ContractError(f"{label}: 'after' can only be {AFTER_COMMIT!r}")
        if "for" in item:
            try:
                parse_for(item["for"], len(data.get("request", [])))
            except ContractError as exc:
                raise ContractError(f"{label}: {exc}") from None
        if not item.get("check", "-").strip():
            raise ContractError(f"{label}: 'check' must not be empty")
        if re.fullmatch(r"c[1-9][0-9]*", item["id"]) is None:
            raise ContractError(f"{label}: invalid id {item['id']!r}")
        if item["id"] in seen:
            raise ContractError(f"{label}: duplicate id {item['id']!r}")
        seen.add(item["id"])
        if not item["text"].strip():
            raise ContractError(f"{label}: 'text' must not be empty")
        if item["status"] not in STATUSES:
            raise ContractError(f"{label}: invalid status {item['status']!r}")
        if item["status"] != "pending" and not item["evidence"].strip():
            raise ContractError(f"{label}: status {item['status']!r} requires evidence")
    return data


def open_criteria(contract: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for c in contract["criteria"] if c["status"] not in DONE_STATUSES]


def is_after_commit(criterion: dict[str, Any]) -> bool:
    return criterion.get("after") == AFTER_COMMIT


def after_commit_open(contract: dict[str, Any]) -> list[dict[str, Any]]:
    """The open criteria that only a step after the commit can prove."""
    return [c for c in open_criteria(contract) if is_after_commit(c)]


def _for(criterion: dict[str, Any]) -> list[str]:
    return [name.strip() for name in criterion.get("for", "").split(",")]


def _is_automatic(criterion: dict[str, Any]) -> bool:
    return set(_for(criterion)) <= {"docs", "gate", "environment"} or criterion[
        "text"
    ].startswith(AUTOMATIC_TEXTS)


def _parts_without(
    criteria: list[dict[str, Any]], contract: dict[str, Any]
) -> list[str]:
    """Request parts that none of the criteria is for. A part that only asks to commit
    or push needs none: later steps lead there."""
    covered = {name for criterion in criteria for name in _for(criterion)}
    covered |= set(_version_control_parts(contract))
    parts = [f"r{n}" for n in range(1, len(contract.get("request", [])) + 1)]
    return [part for part in parts if part not in covered]


def _version_control_parts(contract: dict[str, Any]) -> list[str]:
    """The request parts such as "Commit it and push it to origin"."""
    found = []
    for number, text in enumerate(contract.get("request", []), 1):
        words = set(re.findall(r"[a-z]+", text.lower()))
        if words & {"commit", "push", "merge"} and words <= VERSION_CONTROL_WORDS:
            found.append(f"r{number}")
    return found


def plan_gaps(contract: dict[str, Any]) -> list[str]:
    """What keeps the contract open besides its open criteria."""
    criteria = contract["criteria"]
    gaps = [f"{part} has no criterion" for part in _parts_without(criteria, contract)]
    if (
        criteria
        and not open_criteria(contract)
        and not any(c["status"] == "passed" and not _is_automatic(c) for c in criteria)
    ):
        gaps.append("no requested criterion has passed")
    return gaps


def finished(contract: dict[str, Any], gaps: list[str], commit: bool = False) -> bool:
    """Every criterion is passed or n/a and nothing else is open. Done is more: that
    the report passes, see verdict(). For the `commit`, what comes after it may be open."""
    return bool(contract["criteria"]) and not _open_now(contract, commit) and not gaps


def only_blocked(
    contract: dict[str, Any], gaps: list[str], commit: bool = False
) -> bool:
    """Everything is finished except what waits for the user, and for the `commit`
    what comes after it."""
    statuses = {c["status"] for c in _open_now(contract, commit)}
    return statuses == {"blocked"} and not gaps


def _open_now(contract: dict[str, Any], commit: bool) -> list[dict[str, Any]]:
    """The open criteria; for the `commit`, without what comes after it."""
    left = open_criteria(contract)
    return [c for c in left if not is_after_commit(c)] if commit else left


def takeover_criterion(contract: dict[str, Any]) -> str | None:
    """The first criterion that names the scan of a takeover. It makes the contract one
    of a takeover, also in a later task, which then has to prove the checks too."""
    for c in contract["criteria"]:
        if TAKEOVER_RE.search(f"{c['text']} {c.get('check', '')} {c['evidence']}"):
            return c["id"]
    return None


def _load_text(text: str, label: str) -> dict[str, Any]:
    try:
        return parse_contract(json.loads(text))
    except ContractError as exc:
        raise ContractError(f"invalid contract {label}: {exc}") from None
    except (ValueError, RecursionError) as exc:  # also nested too deep for the parser
        raise ContractError(f"invalid JSON in {label}: {exc}") from None


def load_contract(path: Path, label: str) -> dict[str, Any]:
    if path.is_symlink():
        raise ContractError(f"{label} is a symbolic link; it is not read")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ContractError(f"cannot read {label}: {exc}") from None
    return _load_text(text, label)


def _file_mode(path: Path) -> int:
    try:
        return path.stat().st_mode & 0o777
    except FileNotFoundError:
        mask = os.umask(0)
        os.umask(mask)
        return 0o666 & ~mask


def write_contract(path: Path, contract: dict[str, Any]) -> None:
    _write_text(path, json.dumps(contract, indent=2, ensure_ascii=False) + "\n")


def _write_text(path: Path, text: str) -> None:
    _write_bytes(path, text.encode("utf-8"))


def _write_bytes(path: Path, data: bytes, mode: int | None = None) -> None:
    """Write atomically: temp file in the same directory, then os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        mode = _file_mode(path)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, mode)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def _refuse_symlinked_dir(repo: Repo) -> None:
    """Keep contracts inside the repository: never follow a symlinked directory."""
    path = repo.root
    for part in Path(CONTRACTS_DIR).parts:
        path = path / part
        if path.is_symlink():
            raise ContractError(
                f"{path.relative_to(repo.root).as_posix()} is a symbolic link; "
                "contracts must stay inside the repository"
            )


@contextmanager
def locked(repo: Repo) -> Generator[None, None, None]:
    """Let one process at a time read and rewrite contracts.

    The folder itself is locked, so no lock file can end up in a commit.
    """
    _refuse_symlinked_dir(repo)
    if not repo.contracts_dir.is_dir():
        yield
        return
    folder = os.open(repo.contracts_dir, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with suppress(OSError):  # some network file systems cannot lock a folder
            fcntl.flock(folder, fcntl.LOCK_EX)
        yield
    finally:
        os.close(folder)


def worktree_names(repo: Repo) -> list[str]:
    """Regular contract files; symbolic links are skipped."""
    _refuse_symlinked_dir(repo)
    try:
        entries = sorted(repo.contracts_dir.iterdir())
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise ContractError(f"cannot list {CONTRACTS_DIR}: {exc}") from None
    return [
        p.name
        for p in entries
        if FILE_RE.fullmatch(p.name) and not p.is_symlink() and p.is_file()
    ]


def _staged_names(repo: Repo) -> list[str]:
    proc = _git(repo.root, "ls-files", "-z", "--cached", "--", f"{CONTRACTS_DIR}/")
    if proc.returncode != 0:
        raise ContractError(f"git ls-files failed: {proc.stderr.strip()}")
    names = []
    for rel in proc.stdout.split("\0"):
        parent, _, name = rel.rpartition("/")
        if parent == CONTRACTS_DIR and FILE_RE.fullmatch(name):
            names.append(name)
    return sorted(names)


def resolve_name(names: list[str], ref: str, where: str = "") -> str:
    """Match a file name, an exact slug, or a unique hyphen-bounded suffix."""
    name = Path(ref).name
    if name in names:
        return name
    slug = name.removesuffix(".json")  # a slug with the ending of its file is clear too
    exact = [n for n in names if _slug_of(n) == slug]
    if len(exact) == 1:
        return exact[0]
    if name != slug and not exact:
        raise ContractError(f"no {where}contract file named {name}")
    matches = exact or [
        n for n in names if n[:-5] == name or n[:-5].endswith("-" + name)
    ]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ContractError(f"no {where}contract matches {ref!r}; run `list`")
    raise ContractError(f"{ref!r} is ambiguous: {', '.join(matches)}")


def _slug_of(name: str) -> str:
    match = FILE_RE.fullmatch(name)
    return match.group(2) if match else ""


def _rel(name: str) -> str:
    return f"{CONTRACTS_DIR}/{name}"


def _now() -> datetime:
    return datetime.now().astimezone().replace(microsecond=0)


def _cell(value: str) -> str:
    return value.replace("|", "\\|") or " "


def _some(names: list[str], count: int = NAMES_SHOWN) -> str:
    more = f" and {len(names) - count} more" if len(names) > count else ""
    return ", ".join(names[:count]) + more


def _printable(text: str) -> str:
    """One line that can be printed and stored, whatever a file name contains."""
    return CONTROL_RE.sub(" ", text)


def _plan_lines(contract: dict[str, Any]) -> list[str]:
    lines = []
    for key in PLAN_LISTS:
        items = contract.get(key)
        if not items:
            continue
        lines += ["", f"{key.replace('_', ' ').capitalize()}:"]
        for number, item in enumerate(items, 1):
            lines.append(f"- r{number}: {item}" if key == "request" else f"- {item}")
    return lines


def _criterion_text(criterion: dict[str, Any]) -> str:
    notes = []
    if "for" in criterion:
        notes.append(f"for {criterion['for']}")
    if "check" in criterion:
        notes.append(f"check: {criterion['check']}")
    if is_after_commit(criterion):
        notes.append("after the commit")
    return criterion["text"] + (f" ({'; '.join(notes)})" if notes else "")


def _done_line(contract: dict[str, Any]) -> str:
    criteria = contract["criteria"]
    line = f"**Done:** all {len(criteria)} criteria are passed or n/a."
    skipped = [c["id"] for c in criteria if c["status"] == "n/a"]
    if skipped:
        line += f" Not applicable: {', '.join(skipped)}."
    passed = [c for c in criteria if c["status"] == "passed"]
    left_out = _parts_without(passed, contract)
    if left_out:
        line += f" Request parts with only n/a criteria: {', '.join(left_out)}."
    return line


def render_short(
    contract: dict[str, Any],
    rel: str,
    staged: bool,
    proofs: dict[str, str],
    gaps: list[str],
    earlier: dict[str, set[str]],
) -> str:
    """A few lines for the final answer: what is not met or was not run."""
    criteria = contract["criteria"]
    met = sum(c["status"] == "passed" for c in criteria)
    lines = [
        f"{contract['title']}: {met} of {len(criteria)} criteria are met "
        f"({rel}{', staged' if staged else ''})"
    ]
    for c in criteria:
        state = "open" if c["status"] == "pending" else c["status"]
        if is_after_commit(c) and c["status"] not in SETTLED:
            state += " after the commit"
        if state == "passed":
            if earlier.get(c["id"]):
                state = "stated on an earlier version, not run"
            elif proofs.get(c["id"]) == "ran" or (
                # Without a record it ran in another clone, unless `set` stored it here.
                c["id"] not in earlier and RUN_EVIDENCE_RE.fullmatch(c["evidence"])
            ):
                continue
            else:
                state = "stated, not run"
        reason = f" ({c['evidence']})" if c["evidence"] else ""
        lines.append(f"- {c['id']} {state}: {c['text']}{reason}")
    if not criteria:
        lines.append("- the contract has no criteria")
    return "\n".join(lines + [f"- {gap}" for gap in gaps])


def _command_lines(commands: list[tuple[list[str], str, str]]) -> list[str]:
    """The whole commands of cut_commands() as code blocks."""
    lines = []
    for ids, folder, command in commands:
        ticks = max(map(len, re.findall("`+", command)), default=0)
        fence = "`" * max(3, ticks + 1)
        place = "" if folder == "." else f" in {folder}"
        lines += ["", f"The whole command of {', '.join(ids)}{place}:", ""]
        lines += [fence, command, fence]
    return lines


def render_report(
    contract: dict[str, Any],
    rel: str,
    staged: bool,
    proofs: dict[str, str],
    gaps: list[str],
    commands: list[tuple[list[str], str, str]],
    reads: dict[str, list[str]],
    commit: str,
) -> str:
    """Markdown suitable for an issue or pull request comment."""
    lines = [f"## Contract: {contract['title']}", ""]
    if "issue" in contract:
        lines.append(f"Issue: {contract['issue']}")
    lines.append(f"File: `{rel}`" + (" (staged)" if staged else ""))
    if commit:
        lines.append(
            f"Judged at commit {commit[:12]}, which has the contract as it is: "
            "uncommitted changes do not count."
        )
    if takeover := takeover_criterion(contract):
        (text,) = (c["text"] for c in contract["criteria"] if c["id"] == takeover)
        lines.append(
            f"Takeover: {takeover} names `repo_scan.py --takeover`, so the checks of the "
            "project have to be proven as in a takeover, also in a later task. Is this "
            "no takeover? Then "
            + (
                f"{_without_takeover(rel)}."
                if text == TAKEOVER_CRITERION
                else "say it in other words: "
                f'`contract.py edit {PurePosixPath(rel).stem} {takeover} --text "..."`.'
            )
        )
    lines += _plan_lines(contract)
    lines += ["", "| ID | Status | Criterion | Evidence |", "| --- | --- | --- | --- |"]
    for c in contract["criteria"]:
        proof = proofs.get(c["id"], "")
        if globs := reads.get(c["id"]):
            proof += f", reads only: {' '.join(globs)}"
        proof = f" ({proof})" if proof else ""
        cells = (c["id"], c["status"] + proof, _criterion_text(c), c["evidence"])
        lines.append("| " + " | ".join(_cell(v) for v in cells) + " |")
    lines += [*_command_lines(commands), ""]
    after = [f"{c['id']} ({c['status']})" for c in after_commit_open(contract)]
    if finished(contract, gaps):
        lines.append(_done_line(contract))
    elif staged and finished(contract, gaps, commit=True):
        lines.append(
            f"**Done for the commit:** only what comes after it is open: "
            f"{', '.join(after)}. It stays open past the commit."
        )
    elif not contract["criteria"]:
        lines.append("**Open:** the contract has no criteria.")
    else:
        names = [f"{c['id']} ({c['status']})" for c in open_criteria(contract)]
        lines.append(f"**Open:** {', '.join(names + gaps)}.")
        if after:
            lines.append(f"After the commit: {', '.join(after)}.")
        if only_blocked(contract, gaps, staged):
            lines.append("Only blocked work remains.")
    return "\n".join(lines)


def _summary(
    contract: dict[str, Any], gaps: list[str], done: bool, commit: bool = False
) -> dict[str, Any]:
    """With `commit`, what comes after the commit does not count as open."""
    total = len(contract["criteria"])
    done_count = total - len(open_criteria(contract))
    return {
        "title": contract["title"],
        "issue": contract.get("issue"),
        "created": contract["created"],
        "done": done,
        "criteria_done": done_count,
        "criteria_total": total,
        "open": [c["id"] for c in _open_now(contract, commit)],
        "after_commit": [c["id"] for c in after_commit_open(contract)],
        "gaps": gaps,
        "only_blocked": only_blocked(contract, gaps, commit),
        "takeover": takeover_criterion(contract),
    }


def docs_criteria(start: Path) -> tuple[list[str], list[str]]:
    """Return a criterion for each source that the project follows, and warnings.

    The exceptions stand beside it: next_step.py finds a source by the exact text of
    its criterion, which also has a limit.
    """
    if not DOCS_SCRIPT.is_file():
        return [], []
    found = runpy.run_path(str(DOCS_SCRIPT))["resolve_sources"](start)
    warnings = [f"warning: documentation sources: {e}" for e in found["errors"]]
    criteria = [DOCS_CONFIG_CRITERION] if found["errors"] else []
    for number, source in enumerate(found["sources"], 1):
        label = source["label"]
        for note in (source.get("problem"), source.get("hint")):
            if note:
                warnings.append(f'warning: documentation source "{label}": {note}')
        if source.get("use", "rules") != "rules":
            continue  # to look up, and no requirement
        for text in source.get("exceptions", []):
            warnings.append(f'note: "{label}" does not count here in this: {text}')
        try:
            criteria.append(validate_text(DOCS_CRITERION.format(label), "criterion"))
        except ContractError:  # a name with a secret, or too long
            criteria.append(DOCS_CRITERION.format(f"{source['type']} source {number}"))
    return criteria, warnings


def _load(script: Path) -> dict[str, Any]:
    """What a script beside this one defines. Read once: `report` needs it often."""
    info = script.stat()
    return _loaded(str(script), info.st_mtime_ns, info.st_size)


@cache
def _loaded(script: str, _time: int, _size: int) -> dict[str, Any]:
    return runpy.run_path(script)


def own_check(scan: dict[str, Any], root: Path) -> str:
    """The script of the project's command for all checks when this setup wrote it, which
    runs all of them and remembers what passed; "" for another one."""
    script: str = scan["check_script"](scan["check_command"](root)[0])
    text = script and scan["_read"](root / script)
    return script if text and scan["check_parts"](text) else ""


def project_checks(repo: Repo) -> tuple[list[str], list[str]]:
    """The check that this setup wrote. Without it, the check commands of the project,
    and without any of these, its test folders.

    Returns (commands, what to show for them).
    """
    scan = runpy.run_path(str(SCAN_SCRIPT))  # not `_load`, because it is changed here
    # It shortens its lists for display, which could hide the one check among them.
    scan["manifests"].__globals__["MAX_ITEMS"] = sys.maxsize
    # It runs all of them: nobody has to run one of them beside it again. A script of the
    # project can leave some out, such as one that only lints.
    everything = own_check(scan, repo.root)
    if everything and not scan["is_declined"](repo.root, "scripts/check"):
        return [everything], [everything]
    files, _ = scan["list_files"](repo.root, repo.is_git)
    manifests = scan["manifests"](repo.root, files)
    kinds = {item["kind"] for item in manifests}
    node = next((n for n in ("pnpm", "yarn", "bun") if f"{n} lockfile" in kinds), "npm")
    tools = {"scripts": f"{node} run ", "targets": "make ", "recipes": "just "}
    found = [("", name, "") for name in scan["scripts"](repo.root)]
    found += [
        (tool, name, item["path"].rpartition("/")[0])
        for item in manifests
        for key, tool in tools.items()
        for name in item.get(key, [])
        if not (key == "scripts" and _placeholder(repo.root / item["path"], name))
    ]
    commands, shown = [], []
    for tool, name, folder in found:
        plain = all(PLAIN_NAME_RE.fullmatch(part) for part in (name, folder or "."))
        if plain and CHECK_NAME_RE.search(name) and not NOT_CHECK_RE.search(name):
            commands.append(tool + name)
            shown.append(commands[-1] + (f" in {folder}" if folder else ""))
    if not shown:
        folders = filter(PLAIN_NAME_RE.fullmatch, scan["test_dirs"](files))
        shown = [f"tests in {folder}/" for folder in folders]
    return commands, shown


def _placeholder(manifest: Path, name: str) -> bool:
    """Whether a script of package.json is the one that `npm init` writes, which
    always fails."""
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    scripts = data.get("scripts") if isinstance(data, dict) else None
    text = scripts.get(name) if isinstance(scripts, dict) else None
    return isinstance(text, str) and "no test specified" in text


def _names_command(criterion: dict[str, Any], commands: list[str]) -> bool:
    text = f"{criterion['text']} {criterion.get('check', '')}"
    for command in commands:
        words = re.escape(command).replace(r"\ run\ ", r"\ (?:run\ )?")
        if re.search(rf"(?<![\w/-])(?:\./)?{words}(?![\w-]|[.:/]\w)", text):
            return True
    return False


def _names_takeover(planned: list[dict[str, Any]]) -> bool:
    texts = (f"{c['text']} {c.get('check', '')}" for c in planned)
    return any(map(TAKEOVER_RE.search, texts))


def _called_takeover(repo: Repo, words: list[str], warnings: list[str]) -> bool:
    """Whether the task is called a takeover and the scan still finds what does not have
    the form of this setup, so that a plan without that criterion forgot it."""
    called = (re.sub(r"[\s_-]+", " ", text).strip() for text in words)
    found = filter(None, map(TAKEOVER_TASK_RE.search, called))
    if all(NO_TAKEOVER_RE.search(match.string[: match.start()]) for match in found):
        return False
    try:
        return bool(_load(SCAN_SCRIPT)["scan"](repo.root, False, True)["not_ours"])
    except (Exception, SystemExit) as exc:  # a broken helper must not stop the task
        warnings.append(
            f"warning: cannot tell whether this task is a takeover: {_broken(exc)}. Is it "
            "one? Then create the contract with --takeover"
        )
        return False


def _without_takeover(rel: str) -> str:
    return (
        f"delete `{rel}` and create it again with the same `contract.py new` and "
        "`--no-takeover`"
    )


def gate_criteria(
    repo: Repo, planned: list[dict[str, Any]], takeover: bool
) -> tuple[list[str], list[str]]:
    """Return a criterion for the project's own checks, if needed, and messages."""
    # A takeover replaces the old commands, and `report` asks for the new ones.
    if takeover or any("gate" in _for(criterion) for criterion in planned):
        return [], []
    try:
        commands, shown = project_checks(repo)
        # A planned check of only some of them, such as `npm test`, is not enough.
        named = [
            cmd for cmd in commands if any(_names_command(c, [cmd]) for c in planned)
        ]
        if named and (named == commands or any(map(CHECK_SCRIPT_RE.match, named))):
            return [], []
        if shown:
            count = NAMES_SHOWN
            while count > 1 and len(_some(shown, count)) > TEXT_MAX // 2:
                count -= 1
            text = GATE_CRITERION.format(_some(shown, count))
            more = _some(shown[count:], MORE_CHECKS_SHOWN)
            notes = [f"note: project checks: also found {more}"] if more else []
            return [validate_text(text, "project checks")], notes
        reason = "no check command or test folder found"
    except (Exception, SystemExit) as exc:  # a broken helper must not stop the task
        reason = _printable(f"the search failed with {type(exc).__name__}: {exc}")
    return [], [
        f"warning: project checks: {reason}; if the project has checks, add a "
        "criterion for them"
    ]


def hosted_criteria(repo: Repo, pushes: bool, warnings: list[str]) -> list[str]:
    """The criterion for the hosted CI run of the pushed commit, when the task pushes
    and ENVIRONMENT.md wants hosted CI for the workflows that a push starts: that run
    replaces the local full check."""
    if not pushes:
        return []
    try:
        hosted = _load(HOSTED_SCRIPT)
        if hosted["answer"](repo.root) == hosted["WANTED"]:
            return [HOSTED_CRITERION] if hosted["workflows"](repo.root) else []
    except (Exception, SystemExit) as exc:  # a broken helper must not stop the task
        warnings.append(f"warning: cannot tell whether hosted CI is wanted: {exc}")
    return []


def starts_project(repo: Repo, takeover: bool, warnings: list[str]) -> bool:
    """Whether the task starts the project or takes it over."""
    if not repo.is_git or not DRIFT_SCRIPT.is_file():
        return False
    if takeover:
        return True
    try:
        return bool(_load(DRIFT_SCRIPT)["is_new"](repo.root))
    except (Exception, SystemExit) as exc:  # a broken helper must not stop the task
        warnings.append(
            f"warning: cannot tell whether this task starts a project: {_broken(exc)}"
        )
        return False


def pipeline_criteria(
    repo: Repo, planned: list[dict[str, Any]], starts: bool
) -> list[str]:
    """The proofs of its pipeline, for a new project and a takeover: that its checks stop
    mistakes, and, with packages, the scan of them."""
    texts = [f"{c['text']} {c.get('check', '')}" for c in planned]
    if not starts:
        return []
    try:
        scan = _load(SCAN_SCRIPT)
        files = scan["list_files"](repo.root, True)[0]
        packages = any(scan["has_packages"](repo.root, f.as_posix()) for f in files)
        declined = scan["is_declined"](repo.root, "scripts/check")
    except (Exception, SystemExit):  # a broken helper must not stop the task
        return [PROOF_CRITERION]
    found = []
    # Only its exact text: one that mentions the proof can be about something else.
    if PROOF_CRITERION not in (c["text"] for c in planned) and not declined:
        found.append(PROOF_CRITERION)
    if packages and not any(map(PACKAGES_RE.search, texts)):
        found.append(PACKAGES_CRITERION)
    return found


def environment_criteria(
    repo: Repo, planned: list[dict[str, Any]], starts: bool
) -> list[str]:
    """Return a criterion for a missing environment file, unless one is planned."""
    exists = (repo.root / ENVIRONMENT_FILE).is_file()
    if exists or any(_about_environment(criterion) for criterion in planned):
        return []
    return [ENVIRONMENT_AGENTS_CRITERION if starts else ENVIRONMENT_CRITERION]


def _about_environment(criterion: dict[str, Any]) -> bool:
    text = f"{criterion['text']} {criterion.get('check', '')}"
    return "environment" in _for(criterion) or ENVIRONMENT_FILE in text


def environment_gaps(repo: Repo, contract: dict[str, Any], staged: bool) -> list[str]:
    """Name changed files that say what the project runs on, when nothing in the
    change or in the contract shows that the environment file still holds."""
    exists = (repo.root / ENVIRONMENT_FILE).is_file()
    if staged:
        found_file = _git(repo.root, "cat-file", "-e", f":{ENVIRONMENT_FILE}")
        exists = found_file.returncode == 0
    criteria = contract["criteria"]
    if not exists and any(
        "environment" in _for(c) and c["status"] == "passed" for c in criteria
    ):
        where = "staged" if staged else "in the root of the project"
        return [f"{ENVIRONMENT_FILE} is not {where}, although its criterion is passed"]
    if wrong := _wrong_form(repo, criteria):
        return wrong
    if not repo.is_git or any(_about_environment(criterion) for criterion in criteria):
        return []
    paths = _changed_paths(read_changes(repo), staged)
    if not exists:
        return [f"{ENVIRONMENT_FILE} was removed"] if ENVIRONMENT_FILE in paths else []
    found = _environment_files(repo, paths)
    if not found or ENVIRONMENT_FILE in paths:
        return []
    return [
        f"{_names(found)} changed, but not {ENVIRONMENT_FILE} (update it, or add and "
        "close a criterion that names it and says why it still holds)"
    ]


def _wrong_form(repo: Repo, criteria: list[dict[str, Any]]) -> list[str]:
    """What an environment file that this task wrote lacks to be read by the scripts.

    One that the project had before keeps its own form."""
    if (
        not repo.is_git
        or not any(
            "environment" in _for(c) and c["status"] == "passed" for c in criteria
        )
        or _git(repo.root, "cat-file", "-e", f"HEAD:{ENVIRONMENT_FILE}").returncode == 0
    ):
        return []
    try:
        scan = _load(SCAN_SCRIPT)
        kept = scan["kept_as_it_is"](repo.root)
        found = {
            ENVIRONMENT_FILE: scan["_environment_gap"](repo.root),
            scan["AGENTS_FILE"]: scan["_agents_gap"](repo.root, False),
        }
        return [
            f"{name}: {gap}"
            for name, gap in found.items()
            if gap and not scan["_covers"](kept, name)
        ]
    except (Exception, SystemExit) as exc:  # a broken helper must not stop the task
        raise _broken(exc) from None


def _environment_files(repo: Repo, paths: set[str]) -> set[str]:
    """Those that say what the project runs on."""
    try:
        is_environment_file = _load(SCAN_SCRIPT)["is_environment_file"]
        found = {path for path in paths if is_environment_file(path)}
        return found - _installed_files(repo) if found else found
    except (Exception, SystemExit) as exc:  # a broken helper must not stop the task
        raise _broken(exc) from None


def _installed_files(repo: Repo) -> set[str]:
    """Unchanged or removed files of skills from elsewhere, which say nothing about the
    project."""
    scan, key = _load(SCAN_SCRIPT), ("installed_files", str(repo.root))
    found: set[str] = _remember(
        key,
        lambda: scan["installed_files"](repo.root) | scan["removed_files"](repo.root),
    )
    return found


def _changed_paths(changes: Changes, staged: bool) -> set[str]:
    return set(changes.staged) | (set() if staged else changes.unstaged)


def _broken(exc: BaseException) -> ContractError:
    """The failure of another script, for a warning: it must not stop the task."""
    return ContractError(_printable(f"{type(exc).__name__}: {exc}"))


def interface_files(repo: Repo, staged: bool = False) -> dict[str, str | None]:
    """The changed files that say what a user sees, with their content now, or none when
    the project does not want the rule."""
    changes = read_changes(repo)
    paths = _changed_paths(changes, staged)
    if not paths:
        return {}
    try:
        scan = _load(SCAN_SCRIPT)
        shown = {path for path in paths if scan["is_ui_file"](repo.root, path)}
        shown -= _installed_files(repo) if shown else set()
        if not shown or scan["is_declined"](repo.root, UI_CHECK):
            return {}
    except (Exception, SystemExit) as exc:
        raise _broken(exc) from None
    shown = {path for path in shown if not _only_comments(repo, path, staged)}
    files = {path: blob for path, blob in changes.staged.items() if path in shown}
    if not staged:
        files |= _file_ids(repo, shown & changes.unstaged)
    if _rev_exists(repo, "MERGE_HEAD"):  # what others changed was looked at there
        theirs = _tree_blobs(repo, "MERGE_HEAD", "")
        files = {p: blob for p, blob in files.items() if blob != theirs.get(p)}
    return files


def _only_comments(repo: Repo, path: str, staged: bool) -> bool:
    """Whether a change of a file that was there before only adds or removes comments,
    such as an excuse for a rule of a new check."""
    marks = COMMENT_MARKS.get(PurePosixPath(path).suffix.lower())
    if not marks or _git(repo.root, "cat-file", "-e", f"HEAD:{path}").returncode:
        return False
    # Git also tries a pattern after the last newline: an empty match counts there.
    ignore = (f"-I^[[:space:]]*({marks})", "-I^[[:space:]]+$")
    diff = ("diff", "--quiet", "--no-ext-diff", *(["--cached"] * staged), *ignore)
    return _git(repo.root, *diff, "HEAD", "--", path).returncode == 0


def ui_gaps(repo: Repo, contract: dict[str, Any], staged: bool, name: str) -> list[str]:
    """Name changed interface files when no criterion has a look at how they are now."""
    files = interface_files(repo, staged) if repo.is_git else {}
    if not files:
        return []
    since = []
    looks = _load_looks(repo, name)
    for criterion in contract["criteria"]:
        look = next((k for k in looks[::-1] if criterion["id"] in k["criteria"]), None)
        if look is None or criterion["status"] not in SETTLED:
            continue
        if criterion["status"] == "blocked" and not look["pictures"]:
            return []  # nobody can look here, however the files change
        changed = _changed_since_look(repo, look, files, staged)
        if staged:  # what an earlier look saw is older, and not a part of the file
            changed |= {
                path
                for path, blob in files.items()
                if blob != look["files"].get(path)
                and any(path in k["files"] and k["files"][path] == blob for k in looks)
            }
        since.append(changed)
    changed = min(since, key=len, default=set(files))
    if not changed:
        return []
    return [
        f"{_names(changed)} changed, but nobody has looked at the interface since: open "
        f"it and look (`ui-testing` skill), then `contract.py set {_slug_of(name)} "
        "<criterion> passed --seen <picture, or text of the terminal> --evidence "
        '"<what you saw>"`, for a criterion that no command proves; none is there? '
        f'`contract.py add {_slug_of(name)} --criterion "<what has to look right>"`. '
        "Can nobody see this change, or is it not yours? `passed --seen none` and why. "
        "No pictures here? `--seen <the text of the page or screen in a file>`, and say "
        "in the final answer that nobody looked at a picture"
    ]


def _changed_since_look(
    repo: Repo, look: dict[str, Any], files: dict[str, str | None], staged: bool
) -> set[str]:
    """The interface files that are not as they were at a look. Others do not matter."""
    then = look["files"]
    changed = {p for p, blob in files.items() if p not in then or then[p] != blob}
    if staged:  # only a part of a file, or as it was before a later fix
        now = _file_ids(repo, changed & then.keys())
        return changed - {path for path, blob in now.items() if blob == then[path]}
    # Those that are committed since, or changed back.
    now = _file_ids(repo, then.keys() - files.keys())
    return changed | {path for path, blob in now.items() if blob != then[path]}


def pictures(repo: Repo, name: str) -> list[str]:
    """The pictures and screens of the interface as it is now that still exist, for the
    reviewer."""
    try:
        looks = _load_looks(repo, name)
        files = interface_files(repo) if looks else {}
        return list(
            dict.fromkeys(
                picture["path"]
                for look in looks
                if not _changed_since_look(repo, look, files, staged=False)
                for picture in look["pictures"]
                if _digest(Path(picture["path"])) == picture["hash"]
            )
        )
    except (ContractError, OSError):  # only a help for the reviewer
        return []


def _digest(path: Path) -> str:
    if not path.is_file():
        return ""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_looks(repo: Repo, name: str) -> list[dict[str, Any]]:
    """What `set --seen` stored in this clone, the last look at the end."""
    try:
        text = _runs_path(repo, name, SEEN_DIR).read_text(encoding="utf-8")
        looks = json.loads(text)
        return [k for k in looks if {*k} == LOOK_KEYS]
    except (OSError, ValueError, TypeError):
        return []


def _store_look(repo: Repo, name: str, look: dict[str, Any]) -> list[str]:
    try:
        looks = [*_load_looks(repo, name), look]
        _write_text(_runs_path(repo, name, SEEN_DIR), json.dumps(looks) + "\n")
    except (ContractError, OSError) as exc:
        return [f"warning: cannot remember that you looked: {exc}"]
    return []


def take_look(
    repo: Repo, name: str, ids: list[str], seen: list[str]
) -> tuple[dict[str, Any] | None, list[str]]:
    """Check the pictures of `--seen` and note how the interface files are now."""
    nothing = NOTHING_SEEN in seen
    if nothing and len(seen) > 1:
        raise ContractError("--seen: give pictures or `none`, not both")
    warnings = []
    files: dict[str, str | None] = {}
    if repo.is_git:
        try:
            files = interface_files(repo)
        except ContractError as exc:
            warnings = [f"warning: cannot tell what the look is about: {exc}"]
    found = [] if nothing else [_picture(repo, given, files) for given in seen]
    if not repo.is_git or warnings:
        return None, warnings
    hashes = {picture["hash"]: picture["path"] for picture in found}
    then: dict[bool, set[str]] = {True: set(), False: set()}
    for look in _load_looks(repo, name):
        changed = bool(_changed_since_look(repo, look, files, staged=False))
        then[changed] |= {picture["hash"] for picture in look["pictures"]}
    # One size can look as before when only the other one changed.
    if hashes and hashes.keys() <= then[True] - then[False]:
        raise ContractError(
            f"{next(iter(hashes.values()))} shows the same as before the interface "
            "changed: look at the part that changed. Nobody can see this change? "
            "`--seen none`, with the reason as evidence"
        )
    return {"criteria": ids, "files": files, "pictures": found}, warnings


def _picture(repo: Repo, given: str, files: dict[str, str | None]) -> dict[str, str]:
    """Check a picture, or the text of a terminal, and describe it."""
    path, given = Path(given).expanduser().resolve(), _printable(given)
    if not path.is_file():
        raise ContractError(f"--seen: there is no file {given}")
    if path.stat().st_size > PICTURE_MB * 1_000_000:
        raise ContractError(
            f"{given} has more than {PICTURE_MB} MB; take only the part that changed"
        )
    if repo.is_git and path.is_relative_to(repo.root):
        rel = path.relative_to(repo.root).as_posix()
        if _git(repo.root, "check-ignore", "-q", "--", rel).returncode == 1:
            raise ContractError(
                f"{given} is inside the project and would get into a commit; save "
                "pictures in a temporary folder outside it"
            )
    taken = path.stat().st_mtime_ns
    for name in files:
        with suppress(OSError):  # a deleted file
            if (repo.root / name).lstat().st_mtime_ns > taken:
                raise ContractError(
                    f"{given} is older than the last change of {_printable(name)}; look "
                    "at the interface again and take a new picture"
                )
    content = path.read_bytes()
    return {
        "path": str(path),
        "kind": _kind(path.suffix.lower(), content, given),
        "hash": hashlib.sha256(content).hexdigest(),
    }


def _kind(suffix: str, content: bytes, given: str) -> str:
    """What the content is, whatever its name says."""
    for kind, start in PICTURES.items():
        if re.match(start, content, re.S):
            return kind
    if suffix not in PICTURE_SUFFIXES and b"\0" not in content:
        with suppress(UnicodeDecodeError):
            if content.decode("utf-8").strip():
                return "text"
    raise ContractError(
        f"{given} is no picture (PNG, JPEG, GIF or WebP) and no text of a terminal"
    )


def drift_gaps(
    repo: Repo, contract: dict[str, Any], staged: bool, name: str
) -> list[str]:
    """What the change leaves behind, as project_drift.py finds it, without what a
    criterion settles: one that is closed, or waits for the user, and has its words."""
    if not repo.is_git or not DRIFT_SCRIPT.is_file():
        return []
    if not _changed_paths(read_changes(repo), staged):
        return []
    # Only a reason counts. "README.md names b.sh instead of a.sh" as the text of one is
    # none to keep a.sh, and neither is that a command ran.
    settled = [
        c["evidence"]
        for c in contract["criteria"]
        if c["status"] in SETTLED and not RUN_EVIDENCE_RE.fullmatch(c["evidence"])
    ]
    before = _begun(repo, name).get("project")
    try:
        found = _load(DRIFT_SCRIPT)["gaps"](repo.root, staged, before)
        return _left(found, settled)
    except (Exception, SystemExit) as exc:
        raise _broken(exc) from None


def start_gaps(
    repo: Repo, contract: dict[str, Any], staged: bool, name: str
) -> list[str] | None:
    """What a project lacks that this task starts, or None when it was there before.

    Only the user can say no to one of these, so a criterion settles it only while it is
    blocked: the final answer lists that."""
    before = _begun(repo, name).get("project") if repo.is_git else None
    if not DRIFT_SCRIPT.is_file() or (before or {}).get("new") is False:
        return None
    settled = [
        f"{c['text']} {c['evidence']}"
        for c in contract["criteria"]
        if c["status"] == "blocked"
    ]
    begun = datetime.fromisoformat(contract["created"]).timestamp()
    try:
        find = _load(DRIFT_SCRIPT).get("new_project")
        found = find(repo.root, staged, before, begun) if find else None
        gaps = None if found is None else _left(found, settled)
    except (Exception, SystemExit) as exc:
        raise _broken(exc) from None
    if gaps:
        slug = _slug_of(name)
        gaps[-1] += (
            ". All of this belongs to a new project from its start. Did the user say no "
            f"to a part? Add to {ENVIRONMENT_FILE}: Not wanted: <the name before the "
            "colon>. Is it impossible here? `contract.py add "
            f'{slug} --criterion "<that name>"` and set it to blocked, with the reason'
        )
    return gaps


def _left(found: list[tuple[str, list[str]]], settled: list[str]) -> list[str]:
    """The messages of the findings that no text settles, at most so many."""
    left = [
        _printable(message)
        for message, words in found
        if not any(_has_words(text, words) for text in settled)
    ]
    if len(left) > GAPS_SHOWN:  # after the settled ones, or they hide the others
        left[GAPS_SHOWN - 1] += f". And {len(left) - GAPS_SHOWN} more like these"
    return left[:GAPS_SHOWN]


def _has_words(text: str, words: list[str]) -> bool:
    """Whether a text has all of these words; "linter" is also in "linters"."""
    return bool(words) and all(
        re.search(rf"(?<!\w){re.escape(word)}", text, re.I) for word in words
    )


def read_plan(source: str, allowed: set[str]) -> dict[str, Any]:
    """Read the JSON object of `--from`."""
    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text("utf-8")
        plan = json.loads(text)
    except (OSError, ValueError) as exc:
        raise ContractError(f"cannot read the plan: {exc}") from None
    if not isinstance(plan, dict):
        raise ContractError(f"the plan must be a JSON object: {PLAN_FORM}")
    unknown = sorted(set(plan) - allowed)
    if unknown:
        raise ContractError(
            f"the plan has unknown key(s) {', '.join(unknown)}; "
            f"allowed here: {', '.join(sorted(allowed))}"
        )
    return plan


def plan_lists(
    repo: Repo, plan: dict[str, Any], known_parts: int = 0
) -> dict[str, list[Any]]:
    """Validate the lists of a plan. known_parts are already in the contract."""
    lists: dict[str, list[Any]] = {}
    for key, what in PLAN_LISTS.items():
        items = plan.get(key, [])
        if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
            raise ContractError(f"plan: {key!r} must be an array of strings")
        lists[key] = [
            given_text(repo, item, f"{what} {n}") for n, item in enumerate(items, 1)
        ]
    criteria = plan.get("criteria", [])
    if not isinstance(criteria, list):
        raise ContractError(f"plan: 'criteria' must be an array: {PLAN_FORM}")
    parts = known_parts + len(lists["request"])
    lists["criteria"] = [
        _plan_criterion(repo, item, f"criterion {n}", parts)
        for n, item in enumerate(criteria, 1)
    ]
    return lists


def _plan_criterion(repo: Repo, item: Any, what: str, parts: int) -> dict[str, str]:
    if (
        not isinstance(item, dict)
        or set(item) - {"after"} != set(PLAN_KEYS)
        or not all(isinstance(value, str) for value in item.values())
        or item.get("after", AFTER_COMMIT) != AFTER_COMMIT
    ):
        raise ContractError(
            f"plan: {what} needs exactly the strings for, text and check, such as "
            '{"for": "r1", "text": "...", "check": "..."}, and "after": "commit" when '
            "only a step after the commit can prove it"
        )
    try:
        names = parse_for(item["for"], parts)
    except ContractError as exc:
        raise ContractError(f"plan: {what}: {exc}") from None
    criterion = {
        "for": ", ".join(names),
        "text": given_text(repo, item["text"], what),
        "check": given_text(repo, item["check"], f"{what} check"),
    }
    return criterion | ({"after": AFTER_COMMIT} if "after" in item else {})


def _numbered(items: list[dict[str, str]], first: int) -> list[dict[str, Any]]:
    return [
        {"id": f"c{number}", **item, "status": "pending", "evidence": ""}
        for number, item in enumerate(items, first)
    ]


def _short_items(
    repo: Repo, criteria: list[str], after_commit: bool = False
) -> list[dict[str, str]]:
    after = {"after": AFTER_COMMIT} if after_commit else {}
    return [
        {"text": given_text(repo, text, f"criterion {number}"), **after}
        for number, text in enumerate(criteria, 1)
    ]


def _criterion_lines(criteria: list[dict[str, Any]], prefix: str) -> list[str]:
    lines = []
    for item in criteria:
        purpose = f" [{item['for']}]" if "for" in item else ""
        lines.append(f"  {prefix}{item['id']}{purpose}: {item['text']}")
    return lines


def _uncovered_warnings(contract: dict[str, Any], slug: str) -> list[str]:
    found = [
        f"note: {part} needs no criterion: the commit and the push are later steps, "
        "which `--until commit` or `--until push` asks for"
        for part in _version_control_parts(contract)
    ]
    uncovered = _parts_without(contract["criteria"], contract)
    if not uncovered:
        return found
    return [
        *found,
        f"warning: no criterion for {', '.join(uncovered)}; the contract stays open "
        f"until you add one with `add {slug} --from FILE|-`",
    ]


def _review_warnings(criteria: list[dict[str, Any]]) -> list[str]:
    """Name new criteria whose planned check is only the review of the change."""
    found = []
    for item in criteria:
        text = re.sub(r"\S+\.\w+", " ", item.get("check", item["text"]).lower())
        words = set(re.findall(r"\w+", text))
        if words & REVIEW_WORDS and words <= REVIEW_WORDS | WORDS_AROUND_REVIEW:
            found.append(item["id"])
    if not found:
        return []
    return [
        f"warning: {', '.join(found)}: the review comes after all criteria and is no "
        "check; name a command or what you will look at yourself"
    ]


def _task_words(slug: str) -> set[str]:
    """What a task is about: its slug without numbers, dates and plural endings."""
    words = NUMBER_WORDS_RE.sub("", slug).split("-")
    return {re.sub(r"ies$", "y", word).removesuffix("s") for word in words} - {""}


def similar_tasks(repo: Repo, slug: str, today: str) -> list[dict[str, str]]:
    """Earlier contracts of tasks like this one, the newest first: file name and commit.

    Only when they are from two other days, because one day can have parts of one task.
    Two of three words have to be the same: "update-dependencies" is like
    "update-npm-dependencies", but "fix-login-error" not like "fix-logout-error".
    Finished contracts are deleted, so the history has most of them; a bounded time
    keeps reading it fast.
    """
    names = dict.fromkeys(worktree_names(repo), "")
    if repo.is_git:
        added = _git(
            repo.root,
            "log",
            f"--since={(_now() - TASKS_KEPT).isoformat()}",
            "--diff-filter=A",
            "--no-renames",  # a new contract can look like the deleted one beside it
            "--name-only",
            "--format=%h",
            "--",
            f"{CONTRACTS_DIR}/",
        )
        commit = ""
        for line in added.stdout.split("\n"):
            name = line.removeprefix(f"{CONTRACTS_DIR}/")
            if FILE_RE.fullmatch(name):
                names[name] = names.get(name) or commit
            elif line:
                commit = line
    words = _task_words(slug)
    found = [
        {"name": name, "commit": names[name]}
        for name in sorted(names, reverse=True)
        if not name.startswith(today)
        and 3 * len(words & (other := _task_words(_slug_of(name))))
        >= 2 * len(words | other)
        > 0
    ]
    return found if len({item["name"][:10] for item in found}) > 1 else []


def _similar_note(similar: list[dict[str, str]]) -> list[str]:
    if not similar:
        return []
    shown = [
        item["name"].removesuffix(".json")
        + (f" (`git show {item['commit']}`)" if item["commit"] else "")
        for item in similar
    ]
    return [
        f"note: tasks like this one were done before: {_some(shown, SIMILAR_SHOWN)}. "
        "Look at how. Are some steps the same each time? Then make them a script "
        "(`script-library` skill)"
    ]


def cmd_new(
    repo: Repo,
    slug: str,
    title: str,
    items: list[dict[str, str]],
    lists: dict[str, list[Any]] | None,
    issue: str | None,
    docs_start: Path | None,
    pushes: bool = False,
    takeover: bool | None = None,
) -> Result:
    """Create a contract. lists are those of a plan, None for the short form. A task that
    `pushes` can get a criterion after the commit for hosted CI. `takeover` says whether
    the task is one; None when nobody said it."""
    validate_slug(slug)
    if takeover and _git(repo.root, "rev-parse", "-q", "--verify", "HEAD").returncode:
        raise ContractError(
            "--takeover needs Git with a first commit, which keeps the old files"
        )
    asked = len(items)
    docs, warnings = docs_criteria(docs_start) if docs_start else ([], [])
    if dated := DATED_SLUG_RE.match(slug):  # the file name gets the date
        slug = slug[dated.end() :]
        warnings.append(f"note: the slug takes no date, the file name has it: {slug}")
    named, guessed = _names_takeover(items), False
    if not named and takeover is None:
        words = [slug, title, *(lists["request"] if lists else [])]
        guessed = _called_takeover(repo, words, warnings)
    takes_over = bool(named or takeover or guessed)
    gate, gate_warnings = gate_criteria(repo, items, takes_over)
    warnings += gate_warnings
    starts = starts_project(repo, takes_over, warnings)
    # The short form is for small tasks, which need not start the file.
    env = environment_criteria(repo, items, starts) if lists is not None else []
    forms = [TAKEOVER_CRITERION] if takes_over and not named else []
    proofs = pipeline_criteria(repo, items, starts)
    hosted = hosted_criteria(repo, pushes, warnings)
    for name, texts, after in (
        ("docs", docs, {}),
        ("gate", gate, {}),
        ("environment", env, {}),
        # Before the checks: what the scan names changes files.
        ("risk", forms, {}),
        ("gate", hosted, {"after": AFTER_COMMIT}),
        ("gate", proofs, {}),
    ):
        extra = {} if lists is None else {"for": name}
        items = items + [{**extra, "text": text, **after} for text in texts]
    contract: dict[str, Any] = {
        "version": 1 if lists is None else 2,
        "title": given_text(repo, title, "title"),
        "created": _now().isoformat(),
    }
    if issue is not None:
        contract["issue"] = validate_issue(issue)
    contract.update({key: lists[key] for key in PLAN_LISTS if lists and lists[key]})
    contract["criteria"] = _numbered(items, 1)
    today = contract["created"][:10]
    name = f"{today}-{slug}.json"
    _refuse_symlinked_dir(repo)
    similar = similar_tasks(repo, slug, today)
    repo.contracts_dir.mkdir(parents=True, exist_ok=True)
    pruned: list[str] = []
    with locked(repo):
        existing = [n for n in worktree_names(repo) if _slug_of(n) == slug]
        if existing:
            raise ContractError(f"a contract for slug {slug!r} exists: {existing[0]}")
        if repo.is_git:
            try:
                found = cmd_prune(repo, False)
                pruned = found.data["removed"]
                warnings += [
                    f"warning: invalid contract {item['path']}: {item['error']}"
                    for item in found.data["invalid"]
                ]
            except ContractError as exc:
                warnings.append(f"warning: could not remove finished contracts: {exc}")
        write_contract(repo.contracts_dir / name, contract)
    if guessed:
        warnings.append(
            "note: this task is called a takeover, so it gets the criteria of one: "
            f"`{TAKEOVER_CRITERION}` is {takeover_criterion(contract)}. Is it no "
            f"takeover? Then {_without_takeover(_rel(name))}"
        )
    warnings += _review_warnings(contract["criteria"])
    warnings += _uncovered_warnings(contract, slug) + _similar_note(similar)
    if not repo.is_git:
        warnings.append(
            f"warning: {repo.root} is not a Git repository; the contract cannot "
            "be committed with the work"
        )
    if (
        repo.is_git
        and _git(repo.root, "check-ignore", "-q", "--", _rel(name)).returncode == 0
    ):
        warnings.append(
            f"warning: {_rel(name)} is ignored by Git; contracts are committed "
            "with the work, so fix the ignore rule"
        )
    text = [f"Created {_rel(name)}", *_criterion_lines(contract["criteria"], "")]
    if asked == 1 and lists is None:
        text.append(
            "This form is for a request with one part. Did the user ask for more? Add "
            "each other part, also one that you cannot do, with its criterion: "
            f"`contract.py add {slug} --from -`"
        )
    if pruned:
        text.append(f"Removed {len(pruned)} finished contract(s):")
        text += [f"  {path}" for path in pruned]
    if proofs:
        last = [c["id"] for c in contract["criteria"][-len(proofs) :]]
        comes = "come last: they prove" if len(last) > 1 else "comes last: it proves"
        text.append(f"{' and '.join(last)} {comes} the checks on the final files.")
    data = {"ok": True, "path": _rel(name), "warnings": warnings, "contract": contract}
    data["pruned"] = pruned
    data["similar"] = similar
    return Result(0, data, "\n".join(text), warnings)


def _begin(repo: Repo, result: Result, args: argparse.Namespace) -> None:
    """Note for next_step.py and `report` how the task ends, and how the project was
    before it."""
    name = Path(result.data["path"]).name
    with suppress(ContractError, OSError):  # only helps to tell whose change it is
        _runs_path(repo, name, SEEN_DIR).unlink(missing_ok=True)  # of a deleted one
        changes = read_changes(repo)
        before, plan = {*changes.staged, *changes.unstaged}, ""
        if args.source not in (None, "-"):  # the plan was written for this task
            source = Path(args.source).resolve()
            plan = next((p for p in before if repo.root / p == source), "")
            before.discard(plan)
        if _rev_exists(repo, "MERGE_HEAD"):  # these belong to the merge
            before = set()
        docs = not args.no_docs_sources
        state = {"until": args.until, "docs": docs, "before": sorted(before)}
        state["plan"] = plan
        state["similar"] = result.data["similar"]
        state["project"] = _snapshot(repo, result.warnings)
        _write_text(_runs_path(repo, name, NEXT_DIR), json.dumps(state) + "\n")


def _snapshot(repo: Repo, warnings: list[str]) -> dict[str, Any] | None:
    """How the project is when the task begins, for project_drift.py.

    A contract that is made late misses what this task did before it. HEAD would not:
    but it also lacks the changes that the user had made before the task, which nobody
    can tell apart, and to scan it takes a copy of all files. What HEAD shows without a
    copy, changed documentation and interface files, is compared with it anyway.
    """
    if not DRIFT_SCRIPT.is_file():
        return None
    try:
        found: dict[str, Any] = _load(DRIFT_SCRIPT)["snapshot"](repo.root)
        json.dumps(found)
        return found
    except (Exception, SystemExit) as exc:
        warnings.append(f"warning: cannot note how the project is now: {_broken(exc)}")
        return None


def _load_worktree(repo: Repo, ref: str) -> tuple[str, dict[str, Any]]:
    name = resolve_name(worktree_names(repo), ref)
    return name, load_contract(repo.contracts_dir / name, _rel(name))


def cmd_add(
    repo: Repo,
    ref: str,
    criteria: list[str],
    plan: dict[str, Any] | None,
    after_commit: bool = False,
) -> Result:
    """Add criteria or, with a plan, also request parts and the other lists. Criteria
    `after_commit` stay open past the commit."""
    with locked(repo):
        name, contract = _load_worktree(repo, ref)
        items = _short_items(repo, criteria, after_commit)
        if plan is not None:
            lists = plan_lists(repo, plan, len(contract.get("request", [])))
            if not any(lists.values()):
                raise ContractError(f"the plan adds nothing: {PLAN_FORM}")
            items = lists["criteria"]
            old = contract.pop("criteria")
            contract["version"] = 2
            for key in PLAN_LISTS:
                if lists[key]:
                    contract[key] = contract.get(key, []) + lists[key]
            contract["criteria"] = old  # stays the last key of the file
        numbers = [int(c["id"][1:]) for c in contract["criteria"]]
        added = _numbered(items, max(numbers, default=0) + 1)
        contract["criteria"].extend(added)
        write_contract(repo.contracts_dir / name, contract)
    warnings = _review_warnings(added) + _uncovered_warnings(contract, ref)
    return Result(
        0,
        {"ok": True, "path": _rel(name), "warnings": warnings, "contract": contract},
        "\n".join([f"Updated {_rel(name)}", *_criterion_lines(added, "added ")]),
        warnings,
    )


def cmd_set(
    repo: Repo,
    ref: str,
    ids: list[str],
    status: str,
    evidence: str | None,
    seen: list[str] | None = None,
) -> Result:
    """Set criteria by hand. `seen` are the pictures of a look at the interface."""
    with locked(repo):
        name, contract = _load_worktree(repo, ref)
        matches = _criteria_with(contract, name, ids)
        if status != "pending" and (evidence is None or not evidence.strip()):
            raise ContractError(f"status {status!r} requires --evidence")
        given = evidence if evidence and evidence.strip() else None
        ran = [
            c["id"]
            for c in matches
            if c["status"] == "passed" and RUN_EVIDENCE_RE.fullmatch(c["evidence"])
        ]
        for criterion in matches:
            criterion["status"] = status
            criterion["evidence"] = given_text(repo, given, "evidence") if given else ""
        look, warnings = take_look(repo, name, ids, seen) if seen else (None, [])
        write_contract(repo.contracts_dir / name, contract)
        if status == "passed":
            warnings += _store_stated(repo, name, matches)
            if ran:
                warnings.append(
                    f"warning: this statement replaced the result of a command for "
                    f"{', '.join(ran)}, so nothing repeats that check any more. `run` "
                    f"stores it again; for this statement, `contract.py add "
                    f'{_slug_of(name)} --criterion "..."` gives a criterion'
                )
        if look:
            warnings += _store_look(repo, name, look)
    return Result(
        0,
        {"ok": True, "path": _rel(name), "warnings": warnings, "contract": contract},
        f"Updated {_rel(name)}: {', '.join(ids)} {'is' if len(ids) == 1 else 'are'} "
        f"{status}",
        warnings,
    )


def cmd_edit(
    repo: Repo,
    ref: str,
    criterion_id: str | None,
    text: str | None,
    check: str | None,
    decision: int | None,
) -> Result:
    """Change the text or the check of a criterion, or drop a decision that turned out
    wrong. A changed criterion is open again, so its old result does not count for it."""
    with locked(repo):
        name, contract = _load_worktree(repo, ref)
        slug = _slug_of(name)
        if decision is not None:
            said = _drop_decision(contract, name, decision)
        else:
            (criterion,) = _criteria_with(contract, name, [str(criterion_id)])
            _edit_criterion(repo, contract, criterion, text, check)
        write_contract(repo.contracts_dir / name, contract)
        if decision is None:
            for folder in (RUNS_DIR, STATED_DIR):
                _drop_record(repo, name, folder, str(criterion_id))
            said = (
                f"{criterion_id} is pending again, without evidence, and its recorded run "
                f"no longer counts. Run its check again: `contract.py run {slug} "
                f"{criterion_id} -- COMMAND`"
            )
    text = (
        f"Updated {_rel(name)}: {said}. The review is due again too: a changed "
        "contract ends the approval of commit_guard.py."
    )
    data = {"ok": True, "path": _rel(name), "warnings": [], "contract": contract}
    return Result(0, data, text)


def _drop_decision(contract: dict[str, Any], name: str, number: int) -> str:
    decisions = contract.get("decisions", [])
    if not 1 <= number <= len(decisions):
        raise ContractError(
            f"{_rel(name)} has no decision {number}; it has {len(decisions)}"
        )
    dropped = decisions.pop(number - 1)
    if not decisions:
        del contract["decisions"]
    return (
        f'decision {number} is gone ("{dropped}"). Repeat the checks of the criteria '
        "that depended on it"
    )


def _edit_criterion(
    repo: Repo,
    contract: dict[str, Any],
    criterion: dict[str, Any],
    text: str | None,
    check: str | None,
) -> None:
    what = criterion["id"]
    # The scripts find these by their words, and `new` and `report` add them again.
    if criterion["text"].startswith(AUTOMATIC_TEXTS):
        raise ContractError(
            f"{what} is one that contract.py adds itself and finds by its words, so it "
            "keeps them. Does it not apply? `set` it to n/a with the reason"
        )
    changed = dict(criterion)
    if text is not None:
        changed["text"] = given_text(repo, text, "criterion")
        if changed["text"].startswith(AUTOMATIC_TEXTS):
            raise ContractError(
                "this text is one that contract.py adds itself; give your own words"
            )
    if check is not None:
        changed["check"] = given_text(repo, check, "check")
        contract["version"] = 2  # a check is part of a plan
    if changed == criterion:
        raise ContractError(f"{what} has this text and check already")
    criterion.update(changed, status="pending", evidence="")


def _drop_record(repo: Repo, name: str, folder: str, criterion_id: str) -> None:
    """Forget what `run` or `set` stored for a criterion that changed."""
    records = _load_records(repo, name, folder)
    if records.pop(criterion_id, None) is not None:
        _write_text(_runs_path(repo, name, folder), json.dumps(records) + "\n")


def _store_stated(repo: Repo, name: str, criteria: list[dict[str, Any]]) -> list[str]:
    """Remember locally which files evidence given by hand is about, return warnings.

    It counts as long as the criterion has this evidence. What a documentation source
    says does not change with the code, so its own criterion is left out.
    """
    given = [c for c in criteria if not c["text"].startswith(DOCS_TEXTS)]
    if not repo.is_git or not given:
        return []
    try:
        state = tested_state(repo, read_changes(repo))
        stated = _load_records(repo, name, STATED_DIR)
        stated |= {c["id"]: {"evidence": c["evidence"], **state} for c in given}
        _write_text(_runs_path(repo, name, STATED_DIR), json.dumps(stated) + "\n")
    except (ContractError, OSError) as exc:
        return [UNNOTICED.format(exc)]
    return []


def _criteria_with(
    contract: dict[str, Any], name: str, ids: list[str]
) -> list[dict[str, Any]]:
    known = {c["id"]: c for c in contract["criteria"]}
    unknown = [i for i in ids if i not in known]
    if unknown:
        raise ContractError(f"{_rel(name)} has no criterion {', '.join(unknown)!r}")
    return [known[i] for i in ids]


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _short_command(repo: Repo, argv: list[str], folder: str) -> str:
    """A command for the committed contract: short, one line, and with only the start of
    a long PATH=, so that the check after it stays visible."""
    words = []
    for before, word in zip(["", *argv], argv):
        # In a script the value ends at a space, after `env` it can contain one.
        script = re.fullmatch(r"-\w*c", before) or not word.startswith("PATH=")
        words.append(
            re.sub(
                SETS_PATH_RE.pattern + (r"[^\s;&|]+" if script else ".+"),
                lambda m: _cut(portable(repo, m[0], folder), SHOWN_PATH_MAX),
                word,
            )
        )
    command = portable(repo, _printable(shlex.join(words)), folder)
    return _cut(command, SHOWN_COMMAND_MAX)


def _has_secret(argv: list[str]) -> bool:
    # `--token X` is as secret as `--token=X`, also inside `bash -c '...'`.
    text = " ".join(argv)
    words = text.split()
    pairs = [f"{a}={b}" for a, b in zip(words, words[1:]) if a.startswith("-")]
    return any(SECRET_RE.search(part) for part in (text, *pairs))


def _shown_job(repo: Repo, job: Job, room: int = 0) -> str:
    """The command as evidence shows it, shorter by `room` for what follows it when it
    would be too long. Refuses one that contains a secret."""
    if _has_secret(job.argv):
        raise ContractError(
            "the command looks like it contains a secret, so it was not run; let "
            "the command read the secret from the environment or a file"
        )
    shown = f"`{_short_command(repo, job.argv, job.folder)}`"
    if job.folder != ".":
        shown += f" in {_cut(_printable(job.folder), SHOWN_FOLDER_MAX)}"
    # The rest of the evidence: ": ended by signal 15, 2026-12-25 10:00:00".
    if (over := len(shown) + 40 + room - TEXT_MAX) > 0:
        command = _short_command(repo, job.argv, job.folder)
        shown = shown.replace(command, _cut(command, max(20, len(command) - over)), 1)
    return validate_text(shown, "command")


def refuse_hidden_failure(argv: list[str]) -> None:
    """Refuse a command whose exit code is 0 whatever the check finds.

    It knows the usual forms and lets every unusual one through.
    """
    words = argv
    if PurePosixPath(argv[0]).name == "env":
        words = [w for w in argv[1:] if not re.match(r"-|\w+=", w)] or argv
    found, instead = PurePosixPath(words[0]).name, FAILING_CHECK
    if found not in ALWAYS_PASSES:
        found, instead = _hiding_end(*_shell_script(argv))
    if found:
        raise ContractError(
            f"not run, because `{found}` ends with exit code 0 also when the check "
            f"fails, and the exit code is the result. {instead}"
        )


def _shell_script(argv: list[str]) -> tuple[str, str]:
    """The script of `bash -c`, also behind another command, and the shell's options."""
    shells = (n for n, word in enumerate(argv) if PurePosixPath(word).name in SHELLS)
    options, words = "", iter(argv[next(shells, len(argv)) + 1 :])
    for word in words:
        if not word.startswith(("-", "+")):
            return (word if re.search(r" -\w*c", options) else ""), options
        options += f" {word}"
        if re.fullmatch(r"[-+]\w*[oO]", word):  # its value is the next word
            options += f" {next(words, '')}"
    return "", options


def _hiding_end(script: str, options: str) -> tuple[str, str]:
    """The end of a shell script that hides a failure, and what to do instead."""
    plain = _outline(script)
    statements = [part for part in re.split(r"[;\n]", plain) if part.strip()]
    leaves = r"<<|(?:^|[;&|){\n]|\b(?:then|else|do)\b)\s*exit\b"  # not `echo exit=$?`
    if not statements or re.search(leaves, _outline(script, r"\$?\([^()]*\)")):
        return "", ""
    if re.search(r"[(){}]", statements[-1]):
        return "", ""
    parts = re.split(r"(&&|\|\|)", statements[-1])
    while len(parts) > 1 and parts[-2] == "&&" and _command(parts[-1]) in ALWAYS_PASSES:
        parts = parts[:-2]  # `check && echo done` has the result of the check
    last, settings = _command(parts[-1]), f"{options} {plain}"
    if last in FILTERS and "|" in parts[-1]:
        if "pipefail" in settings or CHECKING_FILTER_RE.search(script):
            return "", ""
        return f"| {last}", (
            f"Leave that out: only the last {OUTPUT_LINES} lines of the output are shown "
            "anyway. Does the check need it? `bash -o pipefail -c '...'`"
        )
    shows = last in FILTERS and len(statements) > 1 and len(parts) == 1
    if not (last in ALWAYS_PASSES or shows and not CHECKING_FILTER_RE.search(script)):
        return "", ""
    if ">" in parts[-1]:  # `echo a > b` can fail
        return "", ""
    if len(parts) > 1:
        return f"|| {last}", "Leave that out."
    if len(statements) == 1:
        return last, FAILING_CHECK
    if re.search(r"(?:^| |\bset\s+)-\w*e|\berrexit\b", settings):
        return "", ""
    return f"; {last}", f"Write `&& {last}`, or leave it out."


def _outline(script: str, groups: str = r"\$?\([^(){}]*\)|\$?\{[^(){}]*\}") -> str:
    """A shell script without quoted text, comments, redirections and these groups."""
    text = QUOTED_RE.sub("_", script.replace("\\\n", " "))
    text = re.sub(r"(?:^|(?<=\s))#.*", "", text, flags=re.M)
    text = re.sub(r"\d*[<>]&[\d-]+", "", text).replace("|&", "|")
    text = re.sub(r"&>>?|>&|>\|", ">", text)
    inner = re.compile(groups)
    while inner.search(text):
        text = inner.sub("_", text)
    return text


def _command(part: str) -> str:
    """The name of the last command of a pipeline, without VARIABLE=value before it."""
    words = [w for w in part.rpartition("|")[2].split() if not re.match(r"\w+=", w)]
    return PurePosixPath(words[0]).name if words else ""


def execute(
    argv: list[str],
    folder: Path,
    env: dict[str, str] | None = None,
    keep: Path | None = None,
) -> tuple[int, str]:
    """Run a command without a shell and return its exit code and last output.

    The output goes to a file, `keep` or a temporary one: with a pipe, a process that
    the command leaves in the background would keep us waiting.
    """
    if not folder.is_dir():
        return 127, (
            f"the folder of this check no longer exists: {folder}\nRun the check "
            "again with its command: contract.py run SLUG IDS -- COMMAND"
        )
    with _output_file(keep) as output:
        try:
            code = subprocess.run(  # noqa: S603 - the caller's own check, no shell
                argv,
                cwd=folder,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                check=False,
            ).returncode
        except OSError as exc:
            # As in a shell. A folder in PATH that nobody may read, as Windows has one
            # in WSL, hides that the program is not there.
            missing = "/" not in argv[0] and shutil.which(argv[0]) is None
            code = 127 if missing or isinstance(exc, FileNotFoundError) else 126
            reason = f"there is no program {argv[0]!r}" if missing else exc
            return code, (
                f"cannot start the command: {reason}\nGive the program and its arguments "
                "as separate words; for pipes or && use: bash -c '...'"
            )
        except KeyboardInterrupt:
            raise ContractError(
                "the check was interrupted; its criteria are unchanged. Last output:\n"
                + _last_lines(output.fileno())
            ) from None
        return code, _last_lines(output.fileno())


def _output_file(keep: Path | None) -> Any:
    """A new file for the output. It can hold what a check prints about secrets, so
    only the user may read it."""
    if keep is None:
        return tempfile.TemporaryFile()
    keep.parent.mkdir(parents=True, exist_ok=True)
    keep.unlink(missing_ok=True)  # another user's file or a link is not written into
    return os.fdopen(os.open(keep, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600), "w+b")


@contextmanager
def _output_lock(path: Path | None) -> Generator[None, None, None]:
    """Hold a shared lock on the output folder while a check writes to it, so that
    `prune` does not remove the folder under it."""
    if path is None:
        yield
        return
    folder = path.parent
    while True:
        folder.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        except FileNotFoundError:
            continue  # removed between mkdir and open: make it again
        try:
            with suppress(OSError):  # some network file systems cannot lock a folder
                fcntl.flock(fd, fcntl.LOCK_SH)
            try:
                same = os.path.samestat(os.fstat(fd), os.stat(folder))
            except FileNotFoundError:
                same = False
            if not same:  # removed while we waited for the lock
                os.close(fd)
                continue
        except BaseException:
            os.close(fd)
            raise
        break
    try:
        yield
    finally:
        os.close(fd)


def _output_path(repo: Repo, name: str, ids: list[str]) -> Path | None:
    """Where the whole output of a run for these criteria stays, in the Git directory."""
    if not repo.is_git:
        return None
    ordered = sorted(ids, key=lambda i: int(i[1:]))
    return _runs_path(repo, f"{Path(name).stem}/{'-'.join(ordered)}.log", OUTPUT_DIR)


def _last_lines(output: int) -> str:
    # pread, because a process in the background still shares the file position.
    start = max(0, os.fstat(output).st_size - OUTPUT_BYTES)
    text = os.pread(output, OUTPUT_BYTES, start).decode("utf-8", "replace")
    lines = text.splitlines()
    if start or len(lines) > OUTPUT_LINES:
        lines = [f"(last {OUTPUT_LINES} lines)", *lines[-OUTPUT_LINES:]]
    return "\n".join(lines)


def _is_contract(path: str) -> bool:
    return path.startswith(f"{CONTRACTS_DIR}/")


def read_changes(repo: Repo) -> Changes:
    key = ("changes", str(repo.root), str(repo.at_commit))
    return _remember(key, lambda: _read_changes(repo))


def _read_changes(repo: Repo) -> Changes:
    if repo.at_commit:  # nothing differs from HEAD there
        head = _git(repo.root, "rev-parse", "-q", "--verify", "HEAD^{commit}").stdout
        return Changes(head.strip() or None, {}, set(), set())
    proc = _git(
        repo.root,
        "status",
        "--porcelain=v2",
        "-z",
        "--branch",
        "--no-ahead-behind",
        "--no-renames",
        "--untracked-files=all",
        "--ignore-submodules=dirty",
    )
    if proc.returncode != 0:
        raise ContractError(f"git status failed: {proc.stderr.strip()}")
    changes = Changes(None, {}, set(), set())
    for entry in filter(None, proc.stdout.split("\0")):
        kind, _, rest = entry.partition(" ")
        if kind == "#":
            name, _, value = rest.partition(" ")
            if name == "branch.oid" and value != "(initial)":
                changes.head = value
        elif kind == "?":
            path = rest.rstrip("/")
            if not (_is_contract(path) or GENERATED_DIRS & set(path.split("/"))):
                changes.unstaged.add(path)
                changes.untracked.add(path)
        else:  # "1 XY sub mH mI mW hH hI path" or "u XY sub m1 m2 m3 mW h1 h2 h3 path"
            fields = rest.split(" ", 9 if kind == "u" else 7)
            state, path = fields[0], fields[-1]
            if _is_contract(path):
                continue
            if kind == "u":
                changes.staged[path] = "unmerged"
            elif state[0] != ".":
                blob = fields[6]
                changes.staged[path] = blob if blob.strip("0") else None
            if kind == "u" or state[1] != ".":
                changes.unstaged.add(path)
    return changes


def _file_ids(repo: Repo, paths: set[str]) -> dict[str, str | None]:
    """Blob IDs as `git add` would store the files, None for a missing file."""
    ids: dict[str, str | None] = {}
    regular = []
    links = {}
    folders = {path.rpartition("/")[0] for path in paths}
    # Git does not look behind a link, so a file "below" one is gone.
    linked = {f for f in folders if (repo.root / f).resolve() != repo.root / f}
    for path in sorted(paths):
        full = repo.root / path
        if path.rpartition("/")[0] in linked:
            ids[path] = None
        elif full.is_symlink():
            links[path] = os.fsencode(os.readlink(full))
        elif (full / ".git").exists():  # a submodule or another repository
            head = _git(full, "rev-parse", "--verify", "-q", "HEAD").stdout
            ids[path] = head or "no commit"
        elif not full.is_file():
            ids[path] = None
        elif os.access(full, os.R_OK):
            regular.append(path)
        else:
            ids[path] = "unreadable"
    if links:
        algorithm = _git(repo.root, "rev-parse", "--show-object-format").stdout.strip()
        for path, target in links.items():
            blob = b"blob %d\0%b" % (len(target), target)
            digest = hashlib.new(algorithm, blob, usedforsecurity=False)
            ids[path] = digest.hexdigest()
    if regular:
        escapes = str.maketrans({"\\": "\\\\", '"': '\\"', "\n": "\\n"})
        names = "".join(f'"{path.translate(escapes)}"\n' for path in regular)
        proc = _git(repo.root, "hash-object", "--stdin-paths", stdin=names)
        blobs = proc.stdout.split()
        if proc.returncode != 0 or len(blobs) != len(regular):
            raise ContractError(f"git hash-object failed: {proc.stderr.strip()}")
        ids.update(zip(regular, blobs))
    return {path: blob and blob.strip() for path, blob in ids.items()}


def tested_state(repo: Repo, changes: Changes) -> dict[str, Any]:
    """The files as they are: a commit and the blob IDs of what differs from it."""

    def find() -> dict[str, Any]:
        files = {**changes.staged, **_file_ids(repo, changes.unstaged)}
        return {"head": changes.head, "files": files}

    key = ("tested_state", str(repo.root), str(repo.at_commit))
    return _remember(key, find)


def untracked_times(repo: Repo, changes: Changes) -> dict[str, int]:
    """When each untracked file was last written."""
    times = {}
    for path in changes.untracked:
        with suppress(OSError):
            times[path] = (repo.root / path).lstat().st_ctime_ns
    return times


class Trees:
    """The files of commits, read once each, to compare what was tested with now."""

    def __init__(self, repo: Repo, ignored: set[str]) -> None:
        self.repo = repo
        self.ignored = ignored
        self.known: dict[str | None, dict[str, str]] = {None: {}}

    def files(self, commit: str | None) -> dict[str, str]:
        if commit not in self.known:
            blobs = _tree_blobs(self.repo, str(commit), "")
            self.known[commit] = {p: b for p, b in blobs.items() if not _is_contract(p)}
        return self.known[commit]

    def blob(self, state: dict[str, Any], path: str) -> str | None:
        return state["files"].get(path, self.files(state["head"]).get(path))

    def differing(self, then: dict[str, Any], now: dict[str, Any]) -> set[str]:
        before, after = self.files(then["head"]), self.files(now["head"])
        paths = {*then["files"], *now["files"]}
        if before is not after:
            paths |= {path for path, _ in before.items() ^ after.items()}
        paths -= self.ignored
        return {p for p in paths if self.blob(then, p) != self.blob(now, p)}


def _runs_path(repo: Repo, name: str, folder: str = RUNS_DIR) -> Path:
    def find() -> Path:
        proc = _git(repo.root, "rev-parse", "--git-path", f"{folder}/{name}")
        if proc.returncode != 0:
            raise ContractError(f"git rev-parse failed: {proc.stderr.strip()}")
        return repo.root / proc.stdout.rstrip("\n")  # an absolute path stays as it is

    return _remember(("runs_path", str(repo.root), folder, name), find)


def _load_records(repo: Repo, name: str, folder: str) -> dict[str, dict[str, Any]]:
    """What this checkout stored per criterion. Unusable data is ignored."""
    if not repo.is_git:
        return {}
    try:
        data = json.loads(_runs_path(repo, name, folder).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {i: record for i, record in data.items() if isinstance(record, dict)}


def _begun(repo: Repo, name: str) -> dict[str, Any]:
    """What `new` noted when the task began, or nothing in another clone."""
    with suppress(ContractError, OSError, ValueError):
        state = _runs_path(repo, name, NEXT_DIR).read_text(encoding="utf-8")
        noted = json.loads(state)
        return noted if isinstance(noted, dict) else {}
    return {}


def _plan_file(repo: Repo, name: str) -> set[str]:
    """The file that `new --from` read. It is no part of the project, so it can go."""
    plan = _begun(repo, name).get("plan")
    return {plan} if isinstance(plan, str) else set()


def load_runs(repo: Repo, name: str) -> dict[str, dict[str, Any]]:
    """What `run` stored. Records of an older version have no hash of PATH, and none
    of the files that the check reads, of how long it took or of what changed."""
    records = _load_records(repo, name, RUNS_DIR)
    return {
        i: r
        for i, r in records.items()
        if {*r, "path_hash"} - RUN_EXTRA_KEYS == RUN_KEYS
        and isinstance(r.get("seconds", 0.0), (int, float))
        and _is_globs(r.get("reads", []))
        and isinstance(r.get("changed", {}), dict)
    }


def _is_globs(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _load_stated(repo: Repo, name: str) -> dict[str, dict[str, Any]]:
    """What `set` stored."""
    records = _load_records(repo, name, STATED_DIR)
    return {i: r for i, r in records.items() if set(r) == STATED_KEYS}


def _path_hash() -> str:
    """A short hash of PATH. Repeated and missing folders make no difference."""
    # An empty entry is the current folder. isdir() is false for a forbidden one.
    folders = dict.fromkeys(f for f in os.get_exec_path() if os.path.isdir(f or "."))
    return hashlib.sha256(os.fsencode(os.pathsep.join(folders))).hexdigest()[:16]


def _files_now(repo: Repo) -> tuple[dict[str, Any], dict[str, int]]:
    """The files as they are, and when each untracked one was written."""
    changes = read_changes(repo)
    return tested_state(repo, changes), untracked_times(repo, changes)


def _tested(
    repo: Repo, before: tuple[dict[str, Any], dict[str, int]]
) -> dict[str, Any]:
    """What a check that has just ended was about: the files as they were `before` it
    started. What changed meanwhile it may have read before or after the change, so
    such a file outdates the run at once. Only the untracked files that it wrote or
    removed, such as a test report, count as it left them; new source code does not,
    because somebody can have written it meanwhile."""
    (then, times), (now, later) = before, _files_now(repo)
    trees = Trees(repo, set())
    wrote = {p for p, time in later.items() if times.get(p) != time}
    wrote |= {p for p in times.keys() - later.keys() if trees.blob(now, p) is None}
    language = _load(SCAN_SCRIPT)["language_of"]
    wrote = {p for p in wrote if not language(PurePosixPath(p))}
    files = then["files"] | {p: trees.blob(now, p) for p in wrote}
    tested = {"head": then["head"], "files": files, "wrote": sorted(wrote)}
    if changed := trees.differing(tested, now):
        tested["changed"] = {p: trees.blob(now, p) for p in sorted(changed)}
    return tested


def _store_result(
    repo: Repo,
    name: str,
    job: Job,
    code: int,
    evidence: str,
    when: datetime,
    before: tuple[dict[str, Any], dict[str, int]] | ContractError | None,
    seconds: float,
) -> list[str]:
    """Set the criteria, remember locally how they were proven, return warnings.
    `before`: _files_now() when the command started, or why nobody can say that."""
    record: dict[str, Any] | None = None
    problem: Exception | None = None
    warnings = []
    if isinstance(before, ContractError):
        problem = before
    elif before:
        try:
            record = {
                "argv": job.argv,
                "folder": job.folder,
                "exit": code,
                "time": when.isoformat(),
                "evidence": evidence,
                # A check that fails can need the other PATH, so that is kept.
                "path_hash": (code and job.path_hash) or _path_hash(),
                "seconds": round(seconds, 1),
                **_tested(repo, before),
            }
            if job.reads:
                record["reads"] = job.reads
        except ContractError as exc:
            problem = exc
    with locked(repo):
        contract = load_contract(repo.contracts_dir / name, _rel(name))
        for criterion in _criteria_with(contract, name, job.ids):
            criterion["status"] = "failed" if code else "passed"
            criterion["evidence"] = evidence
        write_contract(repo.contracts_dir / name, contract)
        if record:
            runs = {**load_runs(repo, name), **dict.fromkeys(job.ids, record)}
            try:
                _write_text(_runs_path(repo, name), json.dumps(runs) + "\n")
            except OSError as exc:
                problem = exc
    if record and not code:
        changed = _relevant(record, set(record.get("changed", ())))
        if _affects(record, changed):
            warnings.append(
                CHANGED_MEANWHILE.format(_names(changed), ", ".join(job.ids))
            )
    return warnings if problem is None else [*warnings, UNNOTICED.format(problem)]


def _run_jobs(repo: Repo, name: str, jobs: list[Job], warnings: list[str]) -> Result:
    kept = [_output_path(repo, name, job.ids) for job in jobs]
    whole = [f"; whole output: {portable(repo, str(k))}" if k else "" for k in kept]
    commands = [_shown_job(repo, job, len(end)) for job, end in zip(jobs, whole)]
    results, lines = [], []
    # So that a check which scans the contracts can leave out the one it proves.
    env = dict(os.environ, **{CONTRACT_ENV: str(repo.contracts_dir / name)})
    for job, command, keep, end in zip(jobs, commands, kept, whole):
        before = None
        if repo.is_git:
            try:
                before = _files_now(repo)
            except ContractError as exc:  # storing the result reports the problem
                before = exc
        with _output_lock(keep):
            started = time.monotonic()
            try:
                code, output = execute(job.argv, repo.root / job.folder, env, keep)
            except ContractError as exc:  # keep the results of the checks before it
                raise ContractError("\n".join([*lines, str(exc)])) from None
            _forget_reads()  # the check may have changed the project files
            seconds = time.monotonic() - started
            when = _now()
            ending = f"exit {code}" if code >= 0 else f"ended by signal {-code}"
            evidence = f"{command}: {ending}, {when:%Y-%m-%d %H:%M:%S}{end}"
            lines += [output] if output else []
            stored = (repo, name, job, code, evidence, when, before, seconds)
            try:
                warnings += _store_result(*stored)
            except ContractError as exc:
                raise ContractError(
                    "\n".join([*lines, f"{evidence}; the result was not stored: {exc}"])
                ) from None
            status = "failed" if code else "passed"
            lines.append(f"{', '.join(job.ids)} {status}: {evidence}")
            results.append(
                {
                    "criteria": job.ids,
                    "status": status,
                    "exit_code": code,
                    "evidence": evidence,
                    "output": output,
                }
            )
    ok = all(result["status"] == "passed" for result in results)
    data = {"ok": ok, "path": _rel(name), "runs": results, "warnings": warnings}
    text = "\n".join(lines) or "Nothing to repeat."
    return Result(0 if ok else 1, data, text, warnings)


def cmd_run(
    repo: Repo,
    ref: str,
    ids: list[str],
    argv: list[str],
    at: Path,
    reads: list[str] | None = None,
) -> Result:
    """Run a check in the folder `at` and set the criteria that it proves.

    The same command gives the same result for each criterion that it proved before,
    so it counts for them too. `reads` are globs of the files that the check reads:
    only a change of one of them outdates its result then.
    """
    name, contract = _load_worktree(repo, ref)
    _criteria_with(contract, name, ids)
    refuse_hidden_failure(argv)
    try:
        folder = at.resolve().relative_to(repo.root).as_posix()
    except ValueError:
        raise ContractError(f"{at} is outside the repository") from None
    same = [
        criterion_id
        for criterion_id, run in _recorded(contract, load_runs(repo, name)).items()
        if (run["argv"], run["folder"]) == (argv, folder)
    ]
    ids = list(dict.fromkeys([*ids, *same]))
    globs = _reads(repo, _criteria_with(contract, name, ids), argv, folder, reads or [])
    job = Job(ids, argv, folder, reads=globs)
    return _run_jobs(repo, name, [job], [])


def _reads(
    repo: Repo,
    criteria: list[dict[str, Any]],
    argv: list[str],
    folder: str,
    reads: list[str],
) -> list[str]:
    """Check the globs of --reads. The proofs that the report asks for always depend on
    all files, else a run could leave out what they have to see."""
    if not reads:
        return []
    for glob in reads:
        if not glob.strip() or glob.startswith("/") or ".." in glob.split("/"):
            raise ContractError(
                f"--reads {glob!r}: give a glob of paths from the root of the "
                "repository, such as 'docs/*' (* also matches /)"
            )
    own = (TAKEOVER_CRITERION, *PROOF_TEXTS)
    proofs = [c["id"] for c in criteria if _is_gate(c) or c["text"] in own]
    if proofs:
        raise ContractError(
            f"--reads is not for {', '.join(proofs)}: the project's checks, their "
            "proofs and the scan of a takeover depend on all files"
        )
    run = {"argv": argv, "exit": 0, "folder": folder}
    try:
        scan = _load(SCAN_SCRIPT)
        script = scan["check_script"](scan["check_command"](repo.root)[0])
        local_ci = scan["local_ci_command"](repo.root).removeprefix("./")
    except (Exception, SystemExit) as exc:  # a broken helper must not stop the task
        raise _broken(exc) from None
    shown = [
        (s, options)
        for s, options in (
            (script, ()),
            (local_ci, ()),
            ("pipeline.py", ("prove",)),
            ("supply_chain.py", ("--worktree",)),
        )
        if s and shows(run, s, options, repo.root)
    ]
    if shown:
        raise ContractError(
            f"--reads is not for a command that runs {shown[0][0]}: it depends on all "
            "files"
        )
    return list(dict.fromkeys(reads))


def cmd_run_again(repo: Repo, ref: str) -> Result:
    """Repeat recorded commands that failed or whose files changed since."""
    name, contract = _load_worktree(repo, ref)
    # Only the local record says what to run. The committed contract may come from
    # somebody else, so it only decides whether a record still applies.
    stored = load_runs(repo, name)
    runs = _recorded(contract, stored)
    jobs: dict[tuple[str, ...], Job] = {}
    if runs:
        trees = Trees(repo, _plan_file(repo, name))
        changes = read_changes(repo)
        now = tested_state(repo, changes)
        output = _own_output(stored, changes, now, trees)
        for criterion_id, run in runs.items():
            changed = _relevant(run, _changed_since(trees, run, now) - output)
            if run["exit"] or _affects(run, changed):
                key = (run["folder"], *run["argv"])
                hashed = run.get("path_hash", "")
                job = Job([], run["argv"], run["folder"], hashed, run.get("reads", []))
                jobs.setdefault(key, job).ids.append(criterion_id)
    repeated = {criterion_id for job in jobs.values() for criterion_id in job.ids}
    left = [
        f"{c['id']} ({c['status']})"
        for c in open_criteria(contract)
        if c["id"] not in repeated and c["status"] != "blocked"
    ]
    other_path = _path_warnings(name, list(jobs.values()))
    for warning in other_path:  # now, because a check can take long or do harm
        print(warning, file=sys.stderr, flush=True)
    warnings: list[str] = []
    if left:
        warnings.append(
            f"warning: not repeated, because `run` has no current result for them: "
            f"{', '.join(left)}; give their command with "
            f"`contract.py run {_slug_of(name)} IDS -- COMMAND`"
        )
    result = _run_jobs(repo, name, list(jobs.values()), warnings)
    result.data["warnings"] = other_path + result.warnings
    return result


def _path_warnings(name: str, jobs: list[Job]) -> list[str]:
    """Name the checks that last passed with another PATH and do not set it."""
    now = _path_hash()
    ids = [
        criterion_id
        for job in jobs
        if job.path_hash not in ("", now) and not _sets_path(job.argv)
        for criterion_id in job.ids
    ]
    if not ids:
        return []
    return [
        f"warning: {', '.join(ids)}: PATH has changed since the check was given or "
        "last passed, so other programs can answer; does it depend on that? Then put "
        f"the right one into the command: `contract.py run {_slug_of(name)} IDS -- env "
        "PATH=... COMMAND`"
    ]


def _sets_path(argv: list[str]) -> bool:
    words = iter(argv)  # any() stops behind the first shell
    return any(PurePosixPath(word).name in {"env", *SHELLS} for word in words) and any(
        SETS_PATH_RE.search(word) for word in words
    )


def _own_output(
    runs: dict[str, dict[str, Any]],
    changes: Changes,
    now: dict[str, Any],
    trees: Trees,
) -> set[str]:
    """Untracked files that are as a check left them, or gone again: test reports.

    Checks that write the same file would otherwise outdate each other forever.
    """
    tracked = changes.staged.keys() | trees.files(changes.head).keys()
    return {
        path
        for run in runs.values()
        for path in run["wrote"]
        if path not in tracked
        and now["files"].get(path) in (None, run["files"].get(path))
    }


def _recorded(
    contract: dict[str, Any], runs: dict[str, dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """The runs whose evidence is still that of their criterion."""
    return {
        c["id"]: runs[c["id"]]
        for c in contract["criteria"]
        if c["id"] in runs and runs[c["id"]]["evidence"] == c["evidence"]
    }


def cut_commands(
    repo: Repo, runs: dict[str, dict[str, Any]]
) -> list[tuple[list[str], str, str]]:
    """What ran where the evidence has only a part: (criteria, folder, command).

    A command that can contain a password is left out."""
    found: dict[tuple[str, str], list[str]] = {}
    for criterion_id, run in runs.items():
        argv, folder = run["argv"], run["folder"]
        command = portable(repo, shlex.join(argv), folder)
        complete = _short_command(repo, argv, folder) == _printable(command)
        if complete or _has_secret(argv) or PASSWORD_RE.search(" ".join(argv)):
            continue
        lines = re.sub(r"[^\n\t]+", lambda m: _printable(m[0]), command)
        found.setdefault((_printable(folder), lines), []).append(criterion_id)
    return [(ids, *key) for key, ids in found.items()]


def _changed_since(trees: Trees, run: dict[str, Any], now: dict[str, Any]) -> set[str]:
    try:
        trees.files(run["head"])
    except ContractError:
        return {UNKNOWN_FILES}
    # What changed while it ran stays open, also when it is now as it was before: the
    # check may have seen the other state.
    return trees.differing(run, now) | (set(run.get("changed", ())) - trees.ignored)


def check_proofs(
    repo: Repo,
    name: str,
    contract: dict[str, Any],
    staged: bool,
    stored: dict[str, dict[str, Any]],
) -> tuple[dict[str, str], dict[str, set[str]], list[str]]:
    """Say which passed criteria `run` proved here and which files changed after
    evidence was given by hand, and warn when files changed."""
    runs = _recorded(contract, stored)
    passed = [c["id"] for c in contract["criteria"] if c["status"] == "passed"]
    ran = {i: runs[i] for i in passed if i in runs and runs[i]["exit"] == 0}
    proofs = {i: "ran" if i in ran else "stated" for i in passed} if stored else {}
    by_hand = _recorded(contract, _load_stated(repo, name))
    stated = {i: by_hand[i] for i in passed if i in by_hand and i not in ran}
    earlier: dict[str, set[str]] = {}
    if not ran and not stated:
        return proofs, earlier, []
    try:
        changes = read_changes(repo)
        trees = Trees(repo, _plan_file(repo, name))
        now = tested_state(repo, changes)
        output = _own_output(stored, changes, now, trees)
        # A run before a change is a gap: outdated().
        warnings = _staged_warnings(repo, ran, changes, trees) if staged else []
        for criterion in contract["criteria"]:
            if then := stated.get(criterion["id"]):
                changed = _changed_since(trees, then, now) - output
                if staged:
                    changed &= _changed_in_commit(trees, then, changes)
                earlier[criterion["id"]] = _outdating(repo, criterion, changed)
        return proofs, earlier, warnings + _stated_warnings(earlier)
    except ContractError as exc:
        return proofs, {}, [f"warning: cannot tell whether files changed: {exc}"]


def _outdating(repo: Repo, criterion: dict[str, Any], changed: set[str]) -> set[str]:
    """The changed files after which a statement can be wrong."""
    if changed and _for(criterion) == ["environment"]:
        return _environment_files(repo, changed) | (changed & {UNKNOWN_FILES})
    if "supply_chain" not in criterion["text"]:  # it runs at the push
        changed = changed - {CHAIN_FILE}
    return {path for path in changed if not _is_documentation(path)}


def _changed_in_commit(
    trees: Trees, then: dict[str, Any], changes: Changes
) -> set[str]:
    """Files of the staged change that differ from how they were then."""
    index = {"head": changes.head, "files": changes.staged}
    return _changed_since(trees, then, index) & {*changes.staged, UNKNOWN_FILES}


def _stated_warnings(earlier: dict[str, set[str]]) -> list[str]:
    # Other words than for `run`: next_step.py must not ask to repeat these checks.
    return [
        f"warning: {', '.join(ids)} {'was' if len(ids) == 1 else 'were'} stated "
        f"before these files changed: {names}; does it still hold? Then repeat `set`, "
        "or say in the final answer that it was seen on an earlier version"
        for ids, names in _by_files(earlier)
    ]


def _names(paths: set[str]) -> str:
    return _some([_printable(path) for path in sorted(paths)])


def _by_files(found: dict[str, set[str]]) -> list[tuple[list[str], str]]:
    """Criteria with the same files together: (criteria, names of the files)."""
    groups: dict[str, list[str]] = {}
    for criterion_id, paths in found.items():
        if paths:
            groups.setdefault(_names(paths), []).append(criterion_id)
    return [(ids, names) for names, ids in groups.items()]


def _is_documentation(path: str) -> bool:
    """Also the stamp that `library.py check` writes for a saved script: no check
    reads it."""
    name = PurePosixPath(path)
    if name.name == CHECKED_STAMP and "skills" in name.parts:
        return True
    steers_agents = name.name in AGENT_NAMES or "skills" in name.parts
    return name.suffix.lower() in DOC_SUFFIXES and not steers_agents


def _is_code(path: str) -> bool:
    return not _is_documentation(path)


def _relevant(run: dict[str, Any], changed: set[str]) -> set[str]:
    """Without the files that a run does not depend on: those that its --reads leave
    out, the scan of this setup, unless the command is about it, and for a proof of the
    pipeline, which takes long and plants its own mistakes in a copy, all but what
    `outdates_proof` names."""
    if reads := run.get("reads"):
        return {
            path
            for path in changed
            if path == UNKNOWN_FILES or any(fnmatchcase(path, glob) for glob in reads)
        }
    about_it = any("supply_chain" in word for word in run["argv"])
    if not about_it and not TAKEOVER_RE.search(" ".join(run["argv"])):
        changed = changed - {CHAIN_FILE}
    # A command that also runs other checks depends on more.
    alone = "&&" not in " ".join(run["argv"])
    if not changed or not alone or not shows(run, "pipeline.py", ("prove",)):
        return changed
    outdates = _load(SCAN_SCRIPT)["outdates_proof"]
    return {path for path in changed if path == UNKNOWN_FILES or outdates(path)}


def _affects(run: dict[str, Any], changed: set[str]) -> bool:
    """Whether changed files can change the result: code, or what the command names. A
    check that also reads the documentation runs again before a push, except the scan
    of a takeover, which is about these files."""
    command = " ".join(run["argv"])
    return any(
        not _is_documentation(path)
        or TAKEOVER_RE.search(command)
        or PurePosixPath(path).name in command
        or "reads" in run  # it said which files it reads
        for path in changed
    )


def shows(
    run: dict[str, Any], script: str, options: Iterable[str], root: Path | None = None
) -> bool:
    """Whether a recorded run started this script with these options and passed. In a
    shell, `|` and `;` can hide that it failed. A name without a folder fits anywhere."""
    text = " ".join(run["argv"])
    text = text.replace(f"{root}/", "") if root else text
    text = text.replace(f"{Path.home()}/", "~/")  # it can have a space
    if (
        run["exit"]
        or run["folder"] != "."
        or re.search(r"[|;\n]|(?<!&)&(?=\s|$)", text)
    ):
        return False
    for part in text.split("&&"):
        words = [word.removeprefix("./") for word in re.split(r"[\s'\"()&]+", part)]
        words = [word for word in words if word and not re.match(r"\w+=", word)]
        names = words if "/" in script else [word.rpartition("/")[2] for word in words]
        if script in names and {*options} <= {*words}:
            before = [w.rpartition("/")[2] for w in words[: names.index(script)]]
            # `timeout 900` and `python3.12` are as good as the same without a number.
            if {re.sub(r"[\d.]+$", "", word) for word in before} <= STARTS_A_SCRIPT:
                return True
            # In a container: `docker run ... image sh scripts/check`, `podman exec`.
            # Inside, the script is started as above, or directly after an image such
            # as node:22 or ghcr.io/a/b; `cat` or `bash -n` there is no run.
            plain = [re.sub(r"[\d.]+$", "", word) for word in before]
            start = next(
                (n for n, w in enumerate(plain) if w not in STARTS_A_SCRIPT), 0
            )
            inside = plain[-1] in STARTS_A_SCRIPT or re.search(r"[:/]", before[-1])
            if (
                plain[start : start + 1] in (["docker"], ["podman"], ["nerdctl"])
                and {"run", "exec"} & {*before}
                and inside
            ):
                return True
        # `npm run check`, when the script `check` of package.json starts it.
        inner = _package_script(root, words) if root else None
        if inner and shows(
            {"argv": [inner], "exit": 0, "folder": "."}, script, options
        ):
            return True
    return False


def _package_script(root: Path, words: list[str]) -> str | None:
    """The text that `npm run <name> -- <options>` and the like starts, from package.json."""
    if not words or words[0] not in ("npm", "pnpm", "yarn", "bun"):
        return None
    rest = words[1:]
    if rest[:1] in (["run"], ["run-script"]):
        rest = rest[1:]
    elif words[0] == "npm" and rest[:1] not in (["test"], ["t"]):
        return None
    if not rest:
        return None
    name = "test" if rest[0] in ("t", "tst") else rest[0]
    try:
        data = json.loads((root / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    scripts = data.get("scripts") if isinstance(data, dict) else None
    text = scripts.get(name) if isinstance(scripts, dict) else None
    extra = [word for word in rest[1:] if word != "--"]
    return " ".join([text, *extra]) if isinstance(text, str) else None


def changes_since(
    repo: Repo, name: str, stored: dict[str, dict[str, Any]], staged: bool = False
) -> Callable[[dict[str, Any]], set[str]]:
    """A function that says which files changed after a recorded run.

    With `staged`, or when the contract is in a commit, a file counts only when it is
    different there too: what others change now is no matter of this task. In a commit,
    neither is what the run saw uncommitted and the commit left out."""
    changes = read_changes(repo)
    trees = Trees(repo, _plan_file(repo, name))
    now = tested_state(repo, changes)
    output = _own_output(stored, changes, now, trees)
    states, commit = [now], ""
    if staged:
        states.append({"head": changes.head, "files": changes.staged})
    elif commit := _commit_of(repo, name):
        states.append({"head": commit, "files": {}})
    count = {*changes.staged, UNKNOWN_FILES} if staged else None

    def since(run: dict[str, Any]) -> set[str]:
        changed = set.intersection(*(_changed_since(trees, run, s) for s in states))
        if commit:
            changed -= _not_taken(trees, run, commit, changed)
        return (changed if count is None else changed & count) - output

    return since


def _not_taken(
    trees: Trees, run: dict[str, Any], commit: str, changed: set[str]
) -> set[str]:
    """Files that a run saw with uncommitted changes which the commit did not take,
    such as one that was never committed: as with `--staged`, they are no part of it."""
    then = {"head": commit, "files": {}}
    return {
        path
        for path in changed & run["files"].keys()
        if trees.blob(then, path) == trees.files(run["head"]).get(path)
    }


def _without_after(contract: dict[str, Any]) -> dict[str, Any]:
    """The contract without the results of the criteria that only a step after its
    commit can prove."""
    criteria = [
        c | {"status": "", "evidence": ""} if is_after_commit(c) else c
        for c in contract["criteria"]
    ]
    return contract | {"criteria": criteria}


def _commit_of(repo: Repo, name: str) -> str:
    """The commit that has the contract as it is now, but for the results of what came
    after it, or "".

    A later commit that only records those results does not move the commit: the
    contract stays judged where its task ended, not at the next task's commit."""
    rel = _rel(name)
    then = _git(repo.root, "rev-parse", "-q", "--verify", f"HEAD:{rel}").stdout.strip()
    if not then or (
        then != _worktree_blob(repo, rel) and not changed_after_commit(repo, name)
    ):
        return ""
    try:
        now = _without_after(load_contract(repo.contracts_dir / name, rel))
    except ContractError:
        return ""
    commits = _git(repo.root, "log", "--format=%H", "HEAD", "--", rel).stdout.split()
    found = ""
    for commit in commits:
        blob = _git(repo.root, "cat-file", "blob", f"{commit}:{rel}").stdout
        try:
            if _without_after(_load_text(blob, rel)) != now:
                break
        except ContractError:
            break
        found = commit
    return found


@dataclass
class Proof:
    """A command that has to pass in this contract, on the files as they are now."""

    command: str
    script: str  # for `shows`, with the options that the run must have
    options: tuple[str, ...]
    text: str  # of the criterion to add for it
    criterion: dict[str, Any] | None  # that is for it already
    matters: Callable[[str], bool]  # whether a change of this file asks for a new run
    # Another script whose passed run counts too: the project's local CI runs all checks.
    instead: str = ""


def _missing_proofs(
    repo: Repo,
    contract: dict[str, Any],
    staged: bool,
    name: str,
    stored: dict[str, dict[str, Any]],
    proofs: list[Proof],
    what: str,
    otherwise: str,
    others: int = 0,
    judged: dict[str, set[str]] | None = None,
) -> list[str]:
    """The gap for those of the proofs that have no run that still counts. `otherwise`
    says what to do when it does not pass, and `others` how many criteria another gap
    adds before. `judged` gets the runs that a proof judges, by criterion, with the
    files that outdate them in the gap: no other rule judges these runs."""
    since = changes_since(repo, name, stored, staged)
    runs = _recorded(contract, stored).items()
    never, old = [], set()
    outdated: dict[str, set[str]] = {}
    for proof in proofs:
        if proof.criterion and proof.criterion["status"] == "blocked":
            continue  # the final answer lists it
        found = {
            i: r
            for i, r in runs
            if shows(r, proof.script, proof.options, repo.root)
            or (proof.instead and shows(r, proof.instead, (), repo.root))
        }
        # The same files as for `run --again`, which repeats only what they outdate.
        changed = {
            i: {
                p
                for p in _relevant(run, since(run))
                if p == UNKNOWN_FILES or proof.matters(p)
            }
            for i, run in found.items()
        }
        if judged is not None:
            for i in found:
                judged.setdefault(i, set())
        if not found:
            never.append(proof)
        elif all(changed.values()):
            old |= min(changed.values(), key=len)
            for i, paths in changed.items():
                outdated[i] = outdated.get(i, set()) | paths
    slug = _slug_of(name)
    number = others + max(int(c["id"][1:]) for c in contract["criteria"])
    if not never:
        if not old:
            return []
        if judged is not None:
            for i, paths in outdated.items():
                judged[i] |= paths
        return [
            f"the run that proves {what} was before these files changed: {_names(old)}; "
            f"repeat it with `contract.py run {slug} --again`"
        ]
    add, run = "", []
    for proof in never:
        if proof.criterion:
            use = proof.criterion["id"]
        else:
            number += 1
            use = f"c{number}"
            add += f' --criterion "{proof.text}"'
        run.append(f"`contract.py run {slug} {use} -- {proof.command}`")
    first = f"`contract.py add {slug}{add}`, then " if add else ""
    return [f"no run proves {what} yet: {first}{' and '.join(run)}. {otherwise}"]


def _is_gate(criterion: dict[str, Any]) -> bool:
    """A criterion for the project's own checks; the proofs that `new` adds have their
    own command."""
    text = criterion["text"]
    if text.startswith(PROOF_TEXTS):
        return False
    gate = GATE_CRITERION.partition("{")[0]
    return "gate" in _for(criterion) or text.startswith((gate, CHECK_CRITERION))


def proof_gaps(
    repo: Repo,
    contract: dict[str, Any],
    staged: bool,
    name: str,
    stored: dict[str, dict[str, Any]],
    new: bool,
    others: int,
    judged: dict[str, set[str]],
) -> list[str]:
    """What no run of the check command itself shows. A new project and a takeover also
    need the proof that this command stops mistakes."""
    if not repo.is_git or not contract["criteria"]:
        return []
    if not (_begun(repo, name) or stored) and _commit_of(repo, name):
        return []  # a finished contract of another clone has no runs here
    everything = new or takeover_criterion(contract) is not None
    try:
        scan = _load(SCAN_SCRIPT)
        command, _ = scan["check_command"](repo.settings)
        declined = scan["is_declined"](repo.settings, "scripts/check")
        local_ci = scan["local_ci_command"](repo.settings)
    except (Exception, SystemExit) as exc:  # a broken helper must not stop the task
        raise _broken(exc) from None
    if not command or declined:
        return []
    script = scan["check_script"](command)
    instead = local_ci.removeprefix("./")

    def code(path: str) -> bool:  # the scan of this setup runs at the push, not here
        return _is_code(path) and path != CHAIN_FILE

    gates = [c for c in contract["criteria"] if _is_gate(c)]
    gates += [
        c for c in contract["criteria"] if not gates and _names_command(c, [script])
    ]
    if everything:
        prove = scan["PIPELINE_PROOF"]
        # One criterion keeps one run: the proof gets its own, also when the criterion
        # of the check command names it too. Another one that names the proof can be
        # about anything, such as its documentation.
        has = [
            c
            for c in contract["criteria"]
            if c["text"] == PROOF_CRITERION and c is not _first(gates)
        ]
        full = command.split()[-1]
        check = Proof(
            command, script, (full,), CHECK_CRITERION, _first(gates), code, instead
        )
        # The hosted run of the pushed commit replaces the local full check.
        hosted = any(
            c["text"] == HOSTED_CRITERION and c["status"] != "n/a"
            for c in contract["criteria"]
        )
        proofs = [
            *([] if hosted else [check]),
            Proof(
                prove,
                "pipeline.py",
                ("prove",),
                PROOF_CRITERION,
                _first(has),
                scan["outdates_proof"],
            ),
        ]
        what = "that the checks of this project stop mistakes"
        otherwise = (
            "Does a mistake get through? Repair the check command and prove it again. Can "
            "one not run here? Set its criterion to blocked, with the reason"
        )
        given = (repo, contract, staged, name, stored, proofs, what, otherwise)
        return _missing_proofs(*given, others, judged)
    gate = _first([c for c in gates if c["status"] == "passed"])
    if not gate:
        return []
    quick = command.rpartition(" ")[0]
    proofs = [Proof(quick, script, (), "", gate, code, instead)]
    what = f"{gate['id']}, the project's own checks,"
    otherwise = (
        f"A passed `{local_ci}` counts too, and the push needs it anyway. "
        if local_ci
        else ""
    ) + (
        "Does only that fail which failed before this task? Then `contract.py set "
        f'{_slug_of(name)} {gate["id"]} n/a --evidence "<its names>"`. Can it only run '
        "in a container? That run counts too: `contract.py run "
        f"{_slug_of(name)} {gate['id']} -- docker run ... sh {script}`"
    )
    given = (repo, contract, staged, name, stored, proofs, what, otherwise)
    return _missing_proofs(*given, judged=judged)


def form_gaps(
    repo: Repo,
    contract: dict[str, Any],
    staged: bool,
    name: str,
    stored: dict[str, dict[str, Any]],
    judged: dict[str, set[str]],
) -> list[str]:
    """The criterion that `new` adds in a takeover needs a run of the scan itself. The
    full check says nothing about old forms, so its result does not count for it."""
    found = [c for c in contract["criteria"] if c["text"] == TAKEOVER_CRITERION]
    if not repo.is_git or not found or found[0]["status"] not in ("passed", "n/a"):
        return []
    if not (_begun(repo, name) or stored) and _commit_of(repo, name):
        return []  # a finished contract of another clone has no runs here
    options = ("--takeover",)
    proof = Proof(
        TAKEOVER_SCAN,
        "repo_scan.py",
        options,
        TAKEOVER_CRITERION,
        found[0],
        lambda _: True,
    )
    what = "that nothing has another form any more"
    otherwise = (
        "Run it in the root of the project. Does it name something that the user keeps? "
        "Then ENVIRONMENT.md gets the line that it gives. Is this no takeover? Then "
        f"{_without_takeover(_rel(name))}"
    )
    given = (repo, contract, staged, name, stored, [proof], what, otherwise)
    return _missing_proofs(*given, judged=judged)


def _brings_packages(repo: Repo, path: str, staged: bool) -> bool:
    """Whether a changed file can bring other packages. The version of the project
    itself, its scripts and its description are no packages."""
    before = _git(repo.root, "show", f"HEAD:{path}")
    if staged:
        shown = _git(repo.root, "show", f":{path}")
        now = None if shown.returncode else shown.stdout
    else:
        now = (repo.root / path).read_text(encoding="utf-8", errors="replace")
    if before.returncode or now is None:
        return True  # a new file
    try:
        if PurePosixPath(path).name in PACKAGE_DATA:
            return _package_data(path, before.stdout) != _package_data(path, now)
    except (ValueError, RecursionError):
        return True
    # A lock file: a package that changes also changes the lines with its source.
    diff = ("diff", "--no-color", "--no-ext-diff", "-U0", *(["--cached"] * staged))
    lines = _git(repo.root, *diff, "HEAD", "--", path).stdout.splitlines()
    changed = [
        line[1:]
        for line in lines
        if line[:1] in "+-" and not line.startswith(("+++ ", "--- "))
    ]
    own = re.compile(r'\s*"?version"?\s*[:=]\s*"?[^"\s,]*"?,?\s*')
    return not all(own.fullmatch(line) or not line.strip() for line in changed)


def _package_data(path: str, text: str) -> Any:
    """A manifest without what names no package."""
    data = json.loads(text) if path.endswith(".json") else tomllib.loads(text)
    if not isinstance(data, dict):
        return data
    tool = data.get("tool")
    poetry = tool.get("poetry") if isinstance(tool, dict) else None
    # package.json and composer.json; pyproject.toml; Cargo.toml; Poetry
    for table in (data, data.get("project"), data.get("package"), poetry):
        if isinstance(table, dict):
            for key in NOT_PACKAGES:
                table.pop(key, None)
    return data


def _first(criteria: list[dict[str, Any]]) -> dict[str, Any] | None:
    return criteria[0] if criteria else None


def package_gaps(
    repo: Repo,
    contract: dict[str, Any],
    staged: bool,
    name: str,
    stored: dict[str, dict[str, Any]],
    new: bool,
    judged: dict[str, set[str]],
) -> list[str]:
    """Ask for the scan of this setup when the change brings other packages."""
    paths = _changed_paths(read_changes(repo), staged) if repo.is_git else set()
    if not repo.is_git or not contract["criteria"] or not (paths or new):
        return []
    try:
        scan = _load(SCAN_SCRIPT)
        script = scan["CHAIN"]
        text = scan["_read"](repo.settings / script) or ""
        kept = scan["_covers"](scan["kept_as_it_is"](repo.settings), script)
        if (
            "KNOWN_BAD" not in text
            or kept
            or scan["is_declined"](repo.settings, "vulnerability scan")
        ):
            return []
        if repo.at_commit and new:
            paths |= _tree_blobs(repo, "HEAD", "").keys()
        elif new:  # the first scan can be of all files, committed or not
            paths |= {p.as_posix() for p in scan["list_files"](repo.root, True)[0]}
            paths |= scan["installed_files"](repo.root)
        packages = {
            path
            for path in paths
            if scan["has_packages"](repo.root, path)
            and (new or _brings_packages(repo, path, staged))
        }
    except (Exception, SystemExit) as exc:  # a broken helper must not stop the task
        raise _broken(exc) from None
    if not packages:
        return []
    if "--worktree" not in text:
        return [
            f"{_names(packages)} changed, but {script} is from an older version of this "
            f"setup: `{scan['SECURITY_SETUP']} --update` replaces it. Do what it prints, "
            "without a question: it belongs to the task"
        ]
    has = [
        c
        for c in contract["criteria"]
        if PACKAGES_RE.search(f"{c['text']} {c.get('check', '')}")
    ]
    command = f"python3 {script} --worktree"
    proof = Proof(
        command,
        "supply_chain.py",
        ("--worktree",),
        PACKAGES_CRITERION,
        _first(has),
        packages.__contains__,
    )
    what = f"that the packages of {_names(packages)} have no known vulnerability"
    otherwise = "Can it not run here? Set its criterion to blocked, with the reason"
    given = (repo, contract, staged, name, stored, [proof], what, otherwise)
    return _missing_proofs(*given, judged=judged)


def outdated(
    repo: Repo,
    contract: dict[str, Any],
    staged: bool,
    name: str,
    stored: dict[str, dict[str, Any]],
    judged: dict[str, set[str]],
) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    """The passed runs whose files changed since: they no longer count, so each is a
    gap. A change of only documentation that the check need not read is a warning.
    The runs in `judged` have their gap already, the one of their proof. Returns the
    gaps, the warnings and the groups of criteria with their files."""
    runs = _recorded(contract, stored)
    ran = {
        c["id"]: runs[c["id"]]
        for c in contract["criteria"]
        if c["status"] == "passed" and c["id"] in runs and runs[c["id"]]["exit"] == 0
    }
    if not ran or not repo.is_git:
        return [], [], []
    since = changes_since(repo, name, stored, staged)
    repeat, documentation = {}, {}
    for criterion_id, run in ran.items():
        if criterion_id in judged:
            continue
        changed = _relevant(run, since(run))
        if _affects(run, changed):
            repeat[criterion_id] = changed
        elif changed:
            documentation[criterion_id] = changed
    slug = _slug_of(name)
    gaps = [
        f"{', '.join(ids)} {'was' if len(ids) == 1 else 'were'} proven before these "
        f"files changed: {names}; repeat the check with `contract.py run {slug} --again`"
        for ids, names in _by_files(repeat)
    ]
    warnings = [
        f"warning: only documentation changed after the check of {', '.join(ids)}: "
        f"{names}; repeat it only if it reads these files, with "
        f"`contract.py run {slug} {','.join(ids)} -- COMMAND`"
        for ids, names in _by_files(documentation)
    ]
    groups: dict[tuple[str, ...], list[str]] = {}
    for criterion_id in ran:
        if paths := judged.get(criterion_id) or repeat.get(criterion_id):
            files = tuple(sorted(_printable(path) for path in paths))
            groups.setdefault(files, []).append(criterion_id)
    found = [
        {"criteria": ids, "files": list(files), "seconds": _longest(ids, ran)}
        for files, ids in groups.items()
    ]
    return gaps, warnings, found


def _longest(ids: list[str], runs: dict[str, dict[str, Any]]) -> float | None:
    """How long the slowest of these runs took, None when no record says it."""
    times = [runs[i]["seconds"] for i in ids if "seconds" in runs[i]]
    return max(times, default=None)


def _staged_warnings(
    repo: Repo,
    ran: dict[str, dict[str, Any]],
    changes: Changes,
    trees: Trees,
) -> list[str]:
    """Compare what was tested with what is going to be committed: what the checks
    saw that the commit lacks."""
    now = {"head": changes.head, "files": changes.staged}
    partly = _file_ids(repo, changes.unstaged & changes.staged.keys())
    saw_more = {}
    also_seen: set[str] = set()
    for criterion_id, run in ran.items():
        differs = _changed_since(trees, run, now)
        also_seen |= _seen_unstaged(differs, run, changes, trees)
        # Tested as it is in the working tree: repeating the check changes nothing.
        saw_more[criterion_id] = {
            path
            for path in differs & partly.keys()
            if trees.blob(run, path) == partly[path]
        }
    warnings = [
        f"warning: {', '.join(ids)} saw {names} with changes that are not staged; "
        "stage them if they belong to the commit, else run the check in a copy of the "
        "staged files (`git checkout-index -a --prefix=FOLDER/`) and enter its result "
        "with `set`"
        for ids, names in _by_files(saw_more)
    ]
    if also_seen:
        warnings.append(
            f"warning: the checks also saw unstaged files: {_names(also_seen)}; stage "
            "them if the commit needs them"
        )
    return warnings


def _seen_unstaged(
    changed: set[str], run: dict[str, Any], changes: Changes, trees: Trees
) -> set[str]:
    """Files that a check saw with content that is not going to be committed."""
    head = trees.files(changes.head)
    return {
        path
        for path in changed
        if path in run["files"]
        and path not in changes.staged
        and (path in changes.unstaged or path not in head)
    }


def change_gaps(
    repo: Repo,
    contract: dict[str, Any],
    staged: bool,
    name: str,
    stored: dict[str, dict[str, Any]],
) -> tuple[list[str], list[str], list[str], list[dict[str, Any]]]:
    """What the change itself still asks for, which of that a commit does not settle,
    what could not be told, and the runs that files changed after, for `outdated`.
    At its commit, only what a contract needs after the commit counts."""
    gaps: dict[str, list[str] | None] = {}
    warnings = []
    given = (repo, contract, staged, name)
    judged: dict[str, set[str]] = {}  # the runs that a proof below judges
    found: list[dict[str, Any]] = []

    def ask(question: str, find: Callable[[], list[str] | None]) -> None:
        try:
            gaps[question] = find()
        except ContractError as exc:
            gaps[question] = None
            warnings.append(f"warning: cannot tell whether {question}: {exc}")

    def runs() -> list[str]:
        later, said, groups = outdated(*given, stored, judged)
        warnings.extend(said)
        found.extend(groups)
        return later

    start = "this task starts a project"
    if repo.at_commit:  # only what was committed counts, and that was checked then
        new = (_begun(repo, name).get("project") or {}).get("new") is True
    else:
        ask(
            f"{ENVIRONMENT_FILE} still holds",
            lambda: environment_gaps(repo, contract, staged),
        )
        ask(start, lambda: start_gaps(*given))
        new = gaps[start] is not None
        ask("the change leaves something behind", lambda: drift_gaps(*given))
    forms = "the scan of the takeover ran"
    ask(forms, lambda: form_gaps(*given, stored, judged))
    packages, proven = "the scan saw the packages", "the project's checks ran"
    if not gaps.get(start):  # with these gaps nobody can prove the checks yet
        ask(packages, lambda: package_gaps(*given, stored, new, judged))
        adds = "\n".join(gaps[packages] or []).count(" --criterion ")
        ask(proven, lambda: proof_gaps(*given, stored, new, adds, judged))
    if not repo.at_commit:
        # After the gaps whose commands name the numbers of criteria that they add.
        ask("somebody looked at the interface", lambda: ui_gaps(*given))
    current = "the checks ran on the files as they are"
    ask(current, runs)
    keys = (start, forms, packages, proven, current)
    of_task = [g for key in keys for g in gaps.get(key) or []]
    every = [gap for gaps_of in gaps.values() for gap in gaps_of or []]
    return every, of_task, warnings, found


def _validate_stored_text(contract: dict[str, Any]) -> None:
    """A hand-edited contract must not carry a secret into a commit either."""
    validate_text(contract["title"], "title")
    for key, what in PLAN_LISTS.items():
        for number, item in enumerate(contract.get(key, []), 1):
            validate_text(item, f"{what} {number}")
    for item in contract["criteria"]:
        for key in ("text", "check", "evidence"):
            if item.get(key, "").strip():
                validate_text(item[key], f"{item['id']} {key}")


@dataclass
class Judgment:
    """What the report finds."""

    stored: dict[str, dict[str, Any]]  # the runs
    proofs: dict[str, str]
    earlier: dict[str, set[str]]
    gaps: list[str]
    of_task: list[str]  # gaps that stay after a commit
    warnings: list[str]
    outdated: list[dict[str, Any]]
    commit: str  # where a committed, unchanged contract was judged, else ""


def judge(repo: Repo, name: str, contract: dict[str, Any], staged: bool) -> Judgment:
    """What the report finds. Without `staged`, a finished contract that is committed
    and unchanged since is judged at its commit: its task ended there, so uncommitted
    work, such as that of the next task, neither fails nor passes it."""
    ended = not staged and finished(contract, plan_gaps(contract))
    commit = _committed(repo, name) if ended else ""
    if not commit:
        return _judge(repo, name, contract, staged, "")
    with _files_at(repo, commit) as folder:
        return _judge(replace(repo, at_commit=folder), name, contract, staged, commit)


def _judge(
    repo: Repo, name: str, contract: dict[str, Any], staged: bool, commit: str
) -> Judgment:
    _validate_stored_text(contract)
    stored = load_runs(repo, name)
    proofs, earlier, warnings = check_proofs(repo, name, contract, staged, stored)
    gaps = plan_gaps(contract)
    of_change, of_task, found, later = change_gaps(repo, contract, staged, name, stored)
    return Judgment(
        stored,
        proofs,
        earlier,
        gaps + of_change,
        gaps + of_task,
        warnings + found,
        later,
        commit,
    )


def verdict(repo: Repo, name: str, contract: dict[str, Any]) -> tuple[bool, list[str]]:
    """Whether a contract is done, which means that its report passes, and else what
    keeps it open."""
    gaps = plan_gaps(contract)
    if not finished(contract, gaps):
        return False, gaps
    try:
        gaps = judge(repo, name, contract, False).gaps
    except ContractError as exc:
        gaps = [f"cannot tell: {exc}"]
    return not gaps, gaps


def changed_after_commit(repo: Repo, name: str) -> bool:
    """Whether the contract differs from its copy in HEAD only in the results of the
    criteria that only a step after that commit can prove."""
    if not repo.is_git:
        return False
    rel = _rel(name)
    proc = _git(repo.root, "cat-file", "blob", f"HEAD:{rel}")
    if proc.returncode != 0:
        return False
    try:
        then = _load_text(proc.stdout, rel)
        now = load_contract(repo.contracts_dir / name, rel)
    except ContractError:
        return False

    return then != now and _without_after(then) == _without_after(now)


def _committed(repo: Repo, name: str) -> str:
    """The commit of a contract whose file, staged copy and copy in HEAD are the same,
    but for the results of what came after the commit, else ""."""
    if not repo.is_git:
        return ""
    rel = _rel(name)
    staged = _worktree_blob(repo, rel) == _index_blobs(repo).get(rel)
    if not staged and not changed_after_commit(repo, name):
        return ""
    return _commit_of(repo, name)


@contextmanager
def _files_at(repo: Repo, commit: str) -> Generator[Path, None, None]:
    """A temporary folder with the files of a commit that name the project's checks."""
    where = (ENVIRONMENT_FILE, "scripts", ".githooks")
    proc = _git(repo.root, "ls-tree", "-r", "-z", commit, "--", *where)
    if proc.returncode != 0:
        raise ContractError(f"git ls-tree {commit} failed: {proc.stderr.strip()}")
    with tempfile.TemporaryDirectory(prefix="prime-contract-") as folder:
        for entry in filter(None, proc.stdout.split("\0")):
            meta, _, path = entry.partition("\t")
            mode, kind, blob = meta.split(" ")
            if kind != "blob" or mode == "120000" or not SETTINGS_RE.fullmatch(path):
                continue
            file = Path(folder, path)
            file.parent.mkdir(parents=True, exist_ok=True)
            text = _git(repo.root, "cat-file", "blob", blob).stdout
            file.write_bytes(text.encode("utf-8", "surrogateescape"))
            file.chmod(0o755 if mode == "100755" else 0o644)
        yield Path(folder)


def cmd_report(repo: Repo, ref: str, staged: bool, short: bool = False) -> Result:
    warnings = []
    if staged:
        if not repo.is_git:
            raise ContractError("--staged needs a Git repository")
        name = resolve_name(_staged_names(repo), ref, "staged ")
        proc = _git(repo.root, "cat-file", "blob", f":{_rel(name)}")
        if proc.returncode != 0:
            raise ContractError(f"{_rel(name)} is not staged: {proc.stderr.strip()}")
        contract = _load_text(proc.stdout, f"{_rel(name)} (staged)")
        _refuse_symlinked_dir(repo)
        if _worktree_blob(repo, _rel(name)) != _index_blobs(repo).get(_rel(name)):
            warnings.append(
                f"warning: the working-tree {_rel(name)} differs from the staged "
                "copy; this report checked the staged copy"
            )
    else:
        name, contract = _load_worktree(repo, ref)
    found = judge(repo, name, contract, staged)
    warnings += found.warnings
    gaps = found.gaps
    done = finished(contract, gaps, commit=staged)
    shown = (contract, _rel(name), staged, found.proofs, gaps)
    runs = _recorded(contract, found.stored)
    reads = {i: run["reads"] for i, run in runs.items() if run.get("reads")}
    text = render_report(*shown, cut_commands(repo, runs), reads, found.commit)
    data = {"ok": done, "path": _rel(name), "staged": staged, "warnings": warnings}
    data["at_commit"] = found.commit or None
    data.update(_summary(contract, gaps, done, staged))
    data["criteria"] = contract["criteria"]
    data["of_task"] = found.of_task  # gaps that stay after a commit
    data["proofs"] = found.proofs
    data["outdated"] = found.outdated  # for next_step.py, which repeats them
    data["markdown"] = text
    if short:
        text = render_short(*shown, found.earlier)
    return Result(0 if done else 1, data, text, warnings)


def _scan(repo: Repo) -> tuple[list[tuple[str, dict[str, Any]]], list[dict[str, str]]]:
    valid, invalid = [], []
    for name in worktree_names(repo):
        try:
            valid.append((name, load_contract(repo.contracts_dir / name, _rel(name))))
        except ContractError as exc:
            invalid.append({"path": _rel(name), "error": str(exc)})
    return valid, invalid


def cmd_list(repo: Repo) -> Result:
    valid, invalid = _scan(repo)
    rows: list[dict[str, Any]] = []
    for name, contract in valid:
        done, gaps = verdict(repo, name, contract)
        row = {"path": _rel(name), **_summary(contract, gaps[:LIST_GAPS], done)}
        row["finished"] = finished(contract, plan_gaps(contract))
        row["committed"] = bool(_committed(repo, name))
        rows.append(row)
    lines = []
    for row in rows:
        state = "done" if row["done"] else "open"
        issue = f" [{row['issue']}]" if row["issue"] else ""
        note = f" ({', '.join(row['gaps'])})" if row["gaps"] else ""
        if row["finished"] and not row["done"]:
            note = f" (report fails: {row['gaps'][0]})"
        lines.append(
            f"{state:4}  {row['criteria_done']}/{row['criteria_total']}  "
            f"{row['path']}  {row['title']}{issue}{note}"
        )
    lines += [f"invalid  {item['error']}" for item in invalid]
    if not lines:
        lines.append(f"No contracts in {CONTRACTS_DIR}.")
    return Result(
        1 if invalid else 0,
        {
            "ok": not invalid,
            "root": str(repo.root),
            "contracts": rows,
            "invalid": invalid,
        },
        "\n".join(lines),
    )


def _tree_blobs(repo: Repo, rev: str, folder: str = CONTRACTS_DIR) -> dict[str, str]:
    """IDs of the files, and of the submodules, below a folder of a commit."""
    key = (str(repo.root), rev, folder)
    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", rev):
        found = _COMMIT_TREES.get(key)
        if found is None:
            found = _COMMIT_TREES[key] = _read_tree_blobs(repo, rev, folder)
        return found
    return _remember(key, lambda: _read_tree_blobs(repo, rev, folder))


def _read_tree_blobs(repo: Repo, rev: str, folder: str) -> dict[str, str]:
    where = ["--", f"{folder}/"] if folder else []
    proc = _git(repo.root, "ls-tree", "-r", "-z", rev, *where)
    if proc.returncode != 0:
        raise ContractError(f"git ls-tree {rev} failed: {proc.stderr.strip()}")
    blobs = {}
    for entry in filter(None, proc.stdout.split("\0")):
        meta, _, path = entry.partition("\t")
        blobs[path] = meta.split(" ")[2]
    return blobs


def _index_blobs(repo: Repo) -> dict[str, str]:
    def find() -> dict[str, str]:
        proc = _git(repo.root, "ls-files", "-s", "-z", "--", f"{CONTRACTS_DIR}/")
        if proc.returncode != 0:
            raise ContractError(f"git ls-files failed: {proc.stderr.strip()}")
        blobs = {}
        for entry in filter(None, proc.stdout.split("\0")):
            meta, _, path = entry.partition("\t")
            _mode, oid, stage = meta.split(" ")
            blobs[path] = oid if stage == "0" else "unmerged"
        return blobs

    return _remember(("index_blobs", str(repo.root)), find)


def _rev_exists(repo: Repo, rev: str) -> bool:
    def find() -> bool:
        proc = _git(repo.root, "rev-parse", "--verify", "-q", f"{rev}^{{commit}}")
        return proc.returncode == 0

    return _remember(("rev_exists", str(repo.root), rev), find)


def _object_format(repo: Repo) -> str:
    def find() -> str:
        proc = _git(repo.root, "rev-parse", "--show-object-format")
        found = proc.stdout.strip() if proc.returncode == 0 else ""
        return found if found in ("sha1", "sha256") else "sha1"

    return _remember(("object_format", str(repo.root)), find)


def _worktree_blob(repo: Repo, rel: str) -> str | None:
    """Blob id of a regular working-tree file, without touching the index."""
    path = repo.root / rel
    if path.is_symlink() or not path.is_file():
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    digest = hashlib.new(_object_format(repo))
    digest.update(f"blob {len(data)}\0".encode("ascii"))
    digest.update(data)
    return digest.hexdigest()


def _branch(repo: Repo) -> str | None:
    def find() -> str | None:
        head = _git(repo.root, "symbolic-ref", "-q", "HEAD")
        return head.stdout.strip() if head.returncode == 0 else None

    return _remember(("branch", str(repo.root)), find)


def _upstream(repo: Repo, branch: str) -> str | None:
    """Configured upstream ref of a branch, even if it is missing."""
    key = ("upstream", str(repo.root), branch)

    def find() -> str | None:
        proc = _git(repo.root, "for-each-ref", "--format=%(upstream)", branch)
        return proc.stdout.strip() or None

    return _remember(key, find)


def _on_a_remote(repo: Repo, rel: str) -> bool:
    """Whether a remote branch has the last commit of a file, as on a new branch."""

    def find() -> bool:
        last = _git(repo.root, "log", "-1", "--format=%H", "HEAD", "--", rel).stdout
        options = ("--count=1", "--contains", last.strip(), "refs/remotes")
        return bool(last and _git(repo.root, "for-each-ref", *options).stdout.strip())

    return _remember(("on_remote", str(repo.root), rel), find)


def _has_remote(repo: Repo) -> bool:
    """Whether the repository has a remote; a failing Git command is an error."""

    def find() -> bool:
        proc = _git(repo.root, "remote")
        if proc.returncode != 0:
            raise ContractError(f"git remote failed: {proc.stderr.strip()}")
        return bool(proc.stdout.strip())

    return _remember(("has_remote", str(repo.root)), find)


def _output_problem(repo: Repo, path: Path) -> str | None:
    """Why the output folder of a contract cannot be removed safely, else None."""
    target = Path(os.path.abspath(path))
    try:
        common = Path(os.path.commonpath([str(repo.root), str(target)]))
    except ValueError:
        common = Path(target.anchor)
    current = common
    parts = target.relative_to(common).parts
    for index, part in enumerate(parts):
        current = current / part
        if not current.is_symlink():
            continue
        if index == len(parts) - 1:
            return "its output folder is a symbolic link; not followed"
        if index == len(parts) - 2:
            return "the folder of its output folder is a symbolic link; not followed"
        return "a folder above its output folder is a symbolic link; not followed"
    if target.exists() and not target.is_dir():
        return "its output folder is not a directory"
    return None


def _claim_output(path: Path) -> int | None:
    """Lock an output folder for removal; None when another process uses it."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except OSError:  # some network file systems cannot lock a folder
        pass
    return fd


def cmd_prune(repo: Repo, dry_run: bool) -> Result:
    """Delete finished contracts whose final commit is committed and pushed, with
    their local records and output folders."""
    if not repo.is_git:
        raise ContractError("prune needs a Git repository")
    valid, invalid = _scan(repo)
    head = _tree_blobs(repo, "HEAD") if _rev_exists(repo, "HEAD") else {}
    index = _index_blobs(repo)
    branch = _branch(repo)
    upstream = _upstream(repo, branch) if branch else None
    remote = None
    if upstream and _rev_exists(repo, upstream):
        remote = _tree_blobs(repo, upstream)
    has_remote = _has_remote(repo)
    judged = {name: verdict(repo, name, c) for name, c in valid}
    done = [name for name, _ in valid if judged[name][0]]
    work: dict[str, str] = {}
    if done:
        paths = [_rel(name) for name in done]
        proc = _git(repo.root, "hash-object", "--no-filters", "--", *paths)
        if proc.returncode != 0:
            raise ContractError(f"git hash-object failed: {proc.stderr.strip()}")
        work = dict(zip(paths, proc.stdout.split()))
    removed, kept, abandoned = [], [], []
    now = _now()
    for name, contract in valid:
        rel = _rel(name)
        if name not in done:
            created = datetime.fromisoformat(contract["created"]).astimezone()
            if now - created > ABANDONED_AFTER:
                abandoned.append({"path": rel, "created": contract["created"]})
            if finished(contract, plan_gaps(contract)):  # but not done: it stays
                kept.append(
                    {"path": rel, "reason": f"report fails: {judged[name][1][0]}"}
                )
            continue
        reason = None
        if rel not in head:
            reason = "not committed in HEAD"
        elif work.get(rel) != head[rel]:
            reason = "working-tree file differs from HEAD"
        elif index.get(rel) != head[rel]:
            reason = "staged copy differs from HEAD"
        elif branch is None:
            reason = "HEAD is detached, so the branch cannot be confirmed"
        elif not has_remote:
            pass  # no remote: the commit is where the task ends
        elif upstream is None:
            if not _on_a_remote(repo, rel):
                reason = "the branch has no upstream, and no remote branch has it"
        elif remote is None:
            reason = f"upstream {upstream} is not available locally"
        elif remote.get(rel) != head[rel]:
            reason = f"not in {upstream} with the same content"
        if reason:
            kept.append({"path": rel, "reason": reason})
            continue
        output = _runs_path(repo, Path(rel).stem, OUTPUT_DIR)
        if problem := _output_problem(repo, output):
            kept.append({"path": rel, "reason": problem})
        else:
            removed.append((rel, output if output.is_dir() else None))
    deleted, outputs = [], []
    for rel, output in removed:
        lock = None
        if output is not None:
            try:
                lock = _claim_output(output)
            except FileNotFoundError:
                output = None
            except OSError as exc:
                kept.append(
                    {
                        "path": rel,
                        "reason": "could not remove its output folder: "
                        f"{exc.strerror or exc}",
                    }
                )
                continue
            if lock is None:
                kept.append(
                    {
                        "path": rel,
                        "reason": "its output folder is in use by another process",
                    }
                )
                continue
        try:
            if dry_run:
                deleted.append(rel)
                if output is not None:
                    outputs.append(output)
                continue
            path = repo.root / rel
            try:
                original = path.read_bytes()
                mode = path.stat().st_mode & 0o777
                path.unlink()
            except OSError as exc:
                kept.append(
                    {
                        "path": rel,
                        "reason": f"could not remove the contract: {exc.strerror or exc}",
                    }
                )
                continue
            if output is not None:
                try:
                    shutil.rmtree(output)
                except OSError as exc:
                    problem = (
                        f"could not remove its output folder: {exc.strerror or exc}"
                    )
                    try:
                        _write_bytes(path, original, mode)
                    except OSError as back:
                        problem += f"; could not restore the contract: {back}"
                    kept.append({"path": rel, "reason": problem})
                    continue
                except BaseException:
                    with suppress(OSError):
                        _write_bytes(path, original, mode)
                    raise
                outputs.append(output)
            for folder in (RUNS_DIR, STATED_DIR, NEXT_DIR, SEEN_DIR):
                _runs_path(repo, Path(rel).name, folder).unlink(missing_ok=True)
            deleted.append(rel)
        finally:
            if lock is not None:
                os.close(lock)
    removed = deleted
    shown = [portable(repo, str(out)) for out in outputs]
    open_count = len(valid) - len(done)
    verb = "Would remove" if dry_run else "Removed"
    lines = [f"{verb} {len(removed)} finished contract(s)."]
    lines += [f"  {rel}" for rel in removed]
    lines += [f"  output {path}" for path in shown]
    if removed and not dry_run:
        lines.append("Stage these deletions with the current task's changes.")
    lines += [f"Kept {item['path']}: {item['reason']}" for item in kept]
    lines.append(f"Open contracts (never pruned): {open_count}")
    if abandoned:
        lines.append(
            "Possibly abandoned (open, created over 14 days ago); tell the user:"
        )
        lines += [f"  {item['path']} (created {item['created']})" for item in abandoned]
    lines += [f"invalid  {item['error']}" for item in invalid]
    return Result(
        1 if invalid else 0,
        {
            "ok": not invalid,
            "dry_run": dry_run,
            "removed": removed,
            "outputs": shown,
            "kept": kept,
            "open": open_count,
            "possibly_abandoned": abandoned,
            "invalid": invalid,
        },
        "\n".join(lines),
    )


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--repo",
        default=argparse.SUPPRESS,
        help="Repository directory (default: current directory; Git toplevel is used)",
    )
    common.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit JSON",
    )
    parser = argparse.ArgumentParser(
        description="Keep a task's done-contract in the repository.",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="command", required=True)
    new = sub.add_parser("new", parents=[common], help="Create a contract")
    new.add_argument("slug")
    new.add_argument("--from", dest="source", metavar="FILE|-", help=PLAN_FORM)
    new.add_argument("--title", help="Short form without a plan, with --criterion")
    new.add_argument("--criterion", action="append")
    new.add_argument("--issue", help="owner/repo#n or https URL of the issue")
    new.add_argument(
        "--until",
        choices=ENDINGS,
        default=ENDINGS[0],
        help="How the task ends, for next_step.py; commit and push only when the user "
        "asked for it",
    )
    new.add_argument(
        "--no-docs-sources",
        action="store_true",
        help="Do not read the documentation source configuration",
    )
    new.add_argument(
        "--takeover",
        action=argparse.BooleanOptionalAction,
        help="The task converts an existing project to this setup: adds the criteria for "
        "the scan, the proof of the checks and the packages",
    )
    add = sub.add_parser("add", parents=[common], help="Add to a contract")
    add.add_argument("contract", help="Slug, unique suffix, or file name")
    what = add.add_mutually_exclusive_group(required=True)
    what.add_argument("--from", dest="source", metavar="FILE|-", help="Plan, no title")
    what.add_argument("--criterion", action="append")
    add.add_argument(
        "--after-commit",
        action="store_true",
        help="The criteria of --criterion can only be proven after the commit, such as "
        "a release or a hosted CI run: they stay open past the commit",
    )
    set_ = sub.add_parser("set", parents=[common], help="Set a criterion status")
    set_.add_argument("contract", help="Slug, unique suffix, or file name")
    set_.add_argument("criterion_ids", metavar="c1[,c2]")
    set_.add_argument("status", choices=STATUSES)
    set_.add_argument("--evidence", help=f"Short evidence (max {TEXT_MAX} chars)")
    set_.add_argument(
        "--seen",
        action="append",
        metavar="FILE|none",
        help="Picture (PNG, JPEG, GIF, WebP) of the changed interface, or the text of a "
        "terminal; can be repeated. Keep the file outside the project until the review "
        "is done. `none` with the reason as evidence when nobody can see the change",
    )
    check = sub.add_parser(
        "run",
        parents=[common],
        help="Run a check and store its result",
        usage="%(prog)s CONTRACT c1[,c2] -- COMMAND... | %(prog)s CONTRACT --again",
        epilog="The command runs without a shell in --repo or the current directory.",
    )
    check.add_argument("contract", help="Slug, unique suffix, or file name")
    check.add_argument("criterion_ids", nargs="?", metavar="c1[,c2]")
    check.add_argument(
        "--again",
        action="store_true",
        help="Repeat recorded checks that failed or whose files changed since",
    )
    check.add_argument(
        "--reads",
        action="append",
        metavar="GLOB",
        help="A glob of the files that the check reads, from the root of the "
        "repository (* also matches /); can be repeated. Only a change of these files "
        "outdates the result then. Not for the project's checks and their proofs",
    )
    change = sub.add_parser(
        "edit",
        parents=[common],
        help="Change a criterion, or drop a decision; it is open again",
        usage="%(prog)s CONTRACT cN [--text TEXT] [--check CHECK] | %(prog)s CONTRACT "
        "--drop-decision N",
    )
    change.add_argument("contract", help="Slug, unique suffix, or file name")
    change.add_argument("criterion_id", nargs="?", metavar="cN")
    change.add_argument("--text", help=f"The new text (max {TEXT_MAX} chars)")
    change.add_argument("--check", help="The new check")
    change.add_argument(
        "--drop-decision",
        type=int,
        metavar="N",
        help="Remove decision N (1 is the first) of the plan",
    )
    report = sub.add_parser(
        "report", parents=[common], help="Markdown report; exit 0 only when done"
    )
    report.add_argument("contract", help="Slug, unique suffix, or file name")
    report.add_argument(
        "--staged", action="store_true", help="Check the copy in the Git index"
    )
    report.add_argument(
        "--short",
        action="store_true",
        help="A few lines for the final answer instead of Markdown",
    )
    sub.add_parser("list", parents=[common], help="List contracts")
    prune = sub.add_parser(
        "prune", parents=[common], help="Delete finished, committed contracts"
    )
    prune.add_argument("--dry-run", action="store_true")
    return parser


def _split_command(argv: list[str]) -> tuple[list[str], list[str]]:
    """Take the command of `run` away before argparse reads its options."""
    if "--" in argv and "run" in argv[: argv.index("--")]:
        split = argv.index("--")
        return argv[:split], argv[split + 1 :]
    return argv, []


def _usage_error(
    args: argparse.Namespace, command: list[str], extra: list[str]
) -> str | None:
    if extra:
        hint = "; put `--` before the command" if args.command == "run" else ""
        return f"unrecognized arguments: {' '.join(extra)}{hint}"
    if args.command == "new":
        short = args.title is not None or args.criterion is not None
        if args.source is not None and short:
            return "new: --from cannot be combined with --title or --criterion"
        if args.source is None and not (args.title is not None and args.criterion):
            return "new: give --from FILE|-, or --title and --criterion"
    if args.command == "add" and args.after_commit and not args.criterion:
        return 'add: --after-commit is for --criterion; a plan says "after": "commit"'
    if args.command == "run":
        if args.again and (args.criterion_ids or command or args.reads):
            return "run: --again takes no criteria, no command and no --reads"
        if not args.again and not (args.criterion_ids and command):
            return "run: give the criteria, then `--` and the command, or --again"
    if args.command == "edit":
        changes = args.text is not None or args.check is not None
        if args.drop_decision is not None and (changes or args.criterion_id):
            return "edit: --drop-decision takes no criterion, --text or --check"
        if args.drop_decision is None and not (args.criterion_id and changes):
            return "edit: give the criterion and --text or --check, or --drop-decision"
    return None


def _new(repo: Repo, args: argparse.Namespace, start: Path) -> Result:
    docs_start = None if args.no_docs_sources else start
    pushes = args.until == "push"
    if args.source is None:
        items = _short_items(repo, args.criterion)
        return cmd_new(
            repo,
            args.slug,
            args.title,
            items,
            None,
            args.issue,
            docs_start,
            pushes,
            args.takeover,
        )
    plan = read_plan(args.source, {"title", "issue", "criteria", *PLAN_LISTS})
    issue = args.issue if args.issue is not None else plan.get("issue")
    if not isinstance(plan.get("title"), str):
        raise ContractError(f"plan: 'title' must be a string: {PLAN_FORM}")
    if issue is not None and not isinstance(issue, str):
        raise ContractError("plan: 'issue' must be a string")
    for key, meaning in (
        ("request", "the parts of the user's request"),
        ("criteria", "how each part is checked"),
    ):
        if not plan.get(key):
            raise ContractError(f"plan: {key!r} is missing, {meaning}: {PLAN_FORM}")
    lists = plan_lists(repo, plan)
    return cmd_new(
        repo,
        args.slug,
        plan["title"],
        lists["criteria"],
        lists,
        issue,
        docs_start,
        pushes,
        args.takeover,
    )


def _split_ids(value: str) -> list[str]:
    return list(dict.fromkeys(i.strip() for i in value.split(",")))


def run(args: argparse.Namespace, command: list[str]) -> Result:
    start = Path(getattr(args, "repo", None) or Path.cwd())
    repo = find_repo(start)
    if args.command == "new":
        result = _new(repo, args, start)
        if repo.is_git:
            _begin(repo, result, args)
        return result
    if args.command == "add":
        plan = None
        if args.source is not None:
            plan = read_plan(args.source, {"criteria", *PLAN_LISTS})
        criteria = args.criterion or []
        return cmd_add(repo, args.contract, criteria, plan, args.after_commit)
    if args.command == "set":
        ids = _split_ids(args.criterion_ids)
        return cmd_set(repo, args.contract, ids, args.status, args.evidence, args.seen)
    if args.command == "run":
        if args.again:
            return cmd_run_again(repo, args.contract)
        ids = _split_ids(args.criterion_ids)
        return cmd_run(repo, args.contract, ids, command, start, args.reads)
    if args.command == "edit":
        return cmd_edit(
            repo,
            args.contract,
            args.criterion_id,
            args.text,
            args.check,
            args.drop_decision,
        )
    if args.command == "report":
        return cmd_report(repo, args.contract, args.staged, args.short)
    if args.command == "list":
        return cmd_list(repo)
    with locked(repo):
        return cmd_prune(repo, args.dry_run)


_NEXT_MODULE: dict[str, Any] | None = None


def _next_step_module() -> dict[str, Any]:
    global _NEXT_MODULE
    if _NEXT_MODULE is None:
        _NEXT_MODULE = runpy.run_path(str(NEXT_SCRIPT))
    return _NEXT_MODULE


def next_step(root: Path, name: str) -> str:
    """What next_step.py says about this contract, else how to ask it."""
    pointer = NEXT_STEP.format(_slug_of(name))
    options = ["--repo", str(root), "--contract", Path(name).stem, "--after"]
    try:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = _next_step_module()["main"](options)
    except (Exception, SystemExit):
        return pointer
    said = out.getvalue().strip()
    return f"\n{said}" if said and code == 0 else pointer


def main(argv: list[str] | None = None) -> int:
    options, command = _split_command(sys.argv[1:] if argv is None else argv)
    parser = _parser()
    args, extra = parser.parse_known_args(options)
    problem = _usage_error(args, command, extra)
    if problem:
        parser.error(problem)
    json_output = getattr(args, "json_output", False)
    try:
        with _stable_reads():
            result = run(args, command)
    except (ContractError, OSError) as exc:
        if json_output:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        print(f"contract.py: error: {exc}", file=sys.stderr)
        return 1
    if json_output:
        print(json.dumps(result.data, indent=2, ensure_ascii=False))
    else:
        print(result.text)
        for warning in result.warnings:
            print(warning, file=sys.stderr)
        if args.command in ("new", "add", "set", "run", "edit"):
            root = find_repo(getattr(args, "repo", None)).root
            print(next_step(root, Path(result.data["path"]).name))
    return result.code


if __name__ == "__main__":
    sys.exit(main())
