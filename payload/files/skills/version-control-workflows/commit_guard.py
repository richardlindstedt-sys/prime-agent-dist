#!/usr/bin/env python3
"""Check that the work you commit or finish is the snapshot that was reviewed.

Stdlib only. `record` stores the staged snapshot's tree id before review or
QA, `review` adds the reviewer's verdict on that tree, which a later record keeps
as long as all changed code is as it was approved, `verify` checks both
immediately before a plain `git commit`, and `check-commit` compares the new
commit afterwards. For work that stays uncommitted, `record --worktree` stores
the tree id that staging every file would give, `tree` prints that id again without
a new record, and `finish` is the final check. A verdict is what the caller
reports: the script cannot prove who reviewed, only that a verdict exists for this
exact tree. Records live in the Git directory
(`git rev-parse --git-path prime-agent-guard/<label>.json`), so they are local
and untracked. This script never stages, commits, amends, pushes or edits hooks:
`--worktree`, `tree` and `finish` use a temporary index and object folder. The only
subprocesses are `git`; contract.py, next_step.py and repo_scan.py are loaded
in-process with runpy.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import io
import json
import os
import re
import runpy
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator, Iterable
from contextlib import contextmanager, redirect_stderr, redirect_stdout, suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

GUARD_DIR = "prime-agent-guard"
VERSION = 1
LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
OID_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
COMMIT_HOOKS = ("pre-commit", "pre-merge-commit", "prepare-commit-msg", "commit-msg")
CONTRACT_SCRIPT = (
    Path(__file__).resolve().parent.parent / "agentic-code-qa" / "contract.py"
)
REAL_CONTRACT = CONTRACT_SCRIPT
SCAN_SCRIPT = CONTRACT_SCRIPT.with_name("repo_scan.py")
PUSH_SCAN = (
    "python3 ~/.prime/agent/skills/delivery-pipeline/supply_chain.py "
    "--commit {} --outgoing <remote>"
)
SCAN_NOTE = (
    "Note: the push command of next_step.py looks for secrets. For a push without it, run "
    "this first: "
)
# A no to the secret scan as a check of the project is none to the look before a push,
# because a pushed secret cannot be taken back. That has a name of its own.
PUSH_LOOK = "secret scan before a push"
NEXT_SCRIPT = CONTRACT_SCRIPT.with_name("next_step.py")
NEXT_STEP = (
    "For the next step, run this with the same options as the last time: "
    "python3 ~/.prime/agent/skills/agentic-code-qa/next_step.py"
)
TREE_CMD = (
    "python3 ~/.prime/agent/skills/version-control-workflows/commit_guard.py tree"
)
NEXT_DIR = "prime-agent-next"  # in the Git directory: what next_step.py remembers
LAST_TASK = f"{NEXT_DIR}/last.json"
# With log.showSignature, `git log` prints more than the asked format.
GIT = ("git", "--no-pager", "-c", "core.fsmonitor=false")
GIT += ("-c", "log.showSignature=false")
# With a temporary index: run no index hook, write no shared index file into the
# real Git directory, and do not spend time on compressing objects.
TEMP_OPTIONS = (
    *("-c", f"core.hooksPath={os.devnull}"),
    *("-c", "core.splitIndex=false"),
    *("-c", "core.compression=0"),
)
TEMP_PREFIX = "worktree-"
STALE_SECONDS = 3600
INDEX_LOCK_SECONDS = 5
# Prime Agent does not repeat a failed gate while `git status` stays the same, and
# a new record or verdict changes only the Git directory.
GATE_HINT = (
    "an autonomous gate runs `finish` again only after a file changed, so repeat a "
    "check with `contract.py run` before you record"
)
LIST_MAX = 50
TEXT_MAX = 300
QA_LABEL = "qa"  # it says which files the checks saw, and gets no verdict
# "skipped" is the decision of the user, whose words are the summary.
VERDICTS = ("approved", "changes-requested", "skipped")
# In the Git directory, for all worktrees: commits that the user wanted without a review,
# and commits that were checked, with the findings that came later.
SKIPPED_FILE = "prime-agent-skipped.json"
CHECKED_FILE = "prime-agent-checked.json"
CHECKED_MAX = 500
ALL_SUBMODULES = "--ignore-submodules=none"  # whatever .gitmodules says
SINCE = "since"  # the key in it for the time when it began
# After this many rounds of fixes, more patching rarely ends the review.
MAX_FIX_ROUNDS = 2
EARLIER_MAX = 10  # earlier trees of a record, for a verdict that is stored late
EARLIER_KEYS = ("earlier", "earlier_reviews")
# Everything else counts as code. `.txt` does too: requirements.txt, CMakeLists.txt.
DOC_SUFFIXES = {".md", ".markdown", ".rst", ".adoc", ".png", ".jpg", ".jpeg", ".gif"}
DOC_NAMES = {"LICENSE", "COPYING", "NOTICE", "AUTHORS", "CHANGELOG"}
# Text that steers agents is code, wherever it is.
AGENT_NAMES = {"AGENTS.md", "CLAUDE.md", "SKILL.md"}
# It only names documentation sources. Everything else beside it stays code.
DOCS_SOURCE = ".prime/agent/docs-source.json"
CONTRACTS_DIR = ".prime/agent/contracts/"
CONTRACT_RE = re.compile(
    re.escape(CONTRACTS_DIR) + r"\d{4}-\d{2}-\d{2}-[a-z0-9]+(?:-[a-z0-9]+)*\.json"
)
BREACH = (
    "committed tree differs from recorded snapshot: pre-commit-review breach; stop push"
)

# What the Git state says stays the same while one command reads it.
_CACHE: dict[Any, Any] | None = None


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


def _remember(key: Any, compute: Any) -> Any:
    if _CACHE is None:
        return compute()
    if key not in _CACHE:
        _CACHE[key] = compute()
    return _CACHE[key]


class GuardError(Exception):
    pass


@dataclass
class Result:
    code: int
    data: dict[str, Any]
    lines: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class Staged:
    """How to run git with the temporary index of `staged_copy`."""

    env: dict[str, str]
    options: list[str]
    unread: list[str] = field(default_factory=list)


def _git(
    cwd: Path, *args: str, temp: Staged | None = None
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", LC_ALL="C")
    command = [*GIT, *(temp.options if temp else ()), *args]
    try:
        proc = subprocess.run(  # noqa: S603 - fixed git command, no shell
            command,
            cwd=cwd,
            env={**env, **(temp.env if temp else {})},
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise GuardError(f"cannot run git: {exc}") from exc
    # Not in text mode, which would change a carriage return.
    out, err = (
        s.decode("utf-8", "surrogateescape") for s in (proc.stdout, proc.stderr)
    )
    return subprocess.CompletedProcess(command, proc.returncode, out, err)


def _out(root: Path, *args: str, temp: Staged | None = None) -> str:
    proc = _git(root, *args, temp=temp)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"exit {proc.returncode}"
        raise GuardError(f"git {args[0]} failed: {detail}")
    return proc.stdout.rstrip("\n")


def repo_root(start: str | Path | None = None) -> Path:
    base = Path.cwd() if start is None else Path(start)
    if not base.is_dir():
        raise GuardError(f"not a directory: {base}")
    proc = _git(base, "rev-parse", "--show-toplevel")
    if proc.returncode != 0 or not proc.stdout.strip():
        raise GuardError(f"not inside a Git worktree: {base}")
    return Path(proc.stdout.rstrip("\n")).resolve()


def _git_path(root: Path, name: str) -> Path:
    def find() -> Path:
        path = Path(_out(root, "rev-parse", "--git-path", name))
        return path if path.is_absolute() else root / path

    return _remember(("git_path", str(root), name), find)


def validate_label(label: str) -> str:
    if LABEL_RE.fullmatch(label) is None:
        raise GuardError(
            f"invalid label {label!r}: use letters, digits, '.', '_' or '-' "
            "(at most 64 characters, starting with a letter or digit)"
        )
    return label


def _quoted(path: str) -> str:
    """Quote a name that cannot be printed as it is."""
    return path if path.isprintable() else repr(path)


def _names(paths: Iterable[str]) -> str:
    """A bounded list of paths."""
    shown = [_quoted(path) for path in paths]
    more = f" and {len(shown) - LIST_MAX} more" if len(shown) > LIST_MAX else ""
    return ", ".join(shown[:LIST_MAX]) + more


def unmerged_paths(root: Path) -> list[str]:
    paths = []
    for entry in filter(None, _out(root, "ls-files", "-u", "-z").split("\0")):
        path = entry.partition("\t")[2]
        if path not in paths:
            paths.append(path)
    return paths


def _refuse_unmerged(root: Path) -> None:
    unmerged = unmerged_paths(root)
    if unmerged:
        raise GuardError(f"unmerged index entries: {_names(unmerged)}")


def index_tree(root: Path, temp: Staged | None = None) -> str:
    """The tree of the index. Git before 2.98 refuses while another command has it
    locked, so wait for that; later versions read the index as it was before."""
    deadline = time.monotonic() + INDEX_LOCK_SECONDS
    while True:
        try:
            return _out(root, "write-tree", temp=temp)
        except GuardError as exc:
            if "index.lock" not in str(exc) or time.monotonic() > deadline:
                raise
        time.sleep(0.05)


@contextmanager
def locked(root: Path) -> Generator[None, None, None]:
    """Let one command at a time change records, so that no verdict is lost."""
    folder = _git_path(root, GUARD_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    fd = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _remove_stale(parent: Path) -> None:
    """Delete the temporary folders of runs that were killed."""
    for folder in parent.glob(f"{TEMP_PREFIX}*"):
        with suppress(FileNotFoundError):  # its own run has just removed it
            age = time.time() - folder.stat().st_mtime
            if folder.is_dir() and age > STALE_SECONDS:
                shutil.rmtree(folder, ignore_errors=True)


def _add_failure(stderr: str) -> str:
    """Say why `git add --all` failed and what to do about it."""
    said = [line for line in stderr.splitlines() if not line.startswith("hint: ")]
    reasons = [line for line in said if line.startswith(("error: ", "fatal: "))]
    reason = "; ".join(reasons) or " ".join(said) or "git add failed"
    if any(os.strerror(code) in reason for code in (errno.ENOSPC, errno.EDQUOT)):
        return (
            "not enough disk space for a temporary copy of the changed files in the "
            "Git directory: free some or ignore large files, then run this again "
            f"({reason})"
        )
    return (
        f"cannot read every file: {reason}; fix or ignore that path, then run this "
        "again"
    )


@contextmanager
def staged_copy(root: Path) -> Generator[Staged, None, None]:
    """A temporary index in which every file is staged, as by `git add --all`.

    The index is a copy and new objects go to a temporary folder. Both are in the
    Git directory, where they cannot become part of the files themselves.
    """
    index = _git_path(root, "index")
    # Quoted, because Git splits this list at colons.
    stores = [json.dumps(str(_git_path(root, "objects").resolve()), ensure_ascii=False)]
    if os.environ.get("GIT_ALTERNATE_OBJECT_DIRECTORIES"):
        stores.append(os.environ["GIT_ALTERNATE_OBJECT_DIRECTORIES"])
    parent = _git_path(root, GUARD_DIR)
    parent.mkdir(parents=True, exist_ok=True)
    _remove_stale(parent)
    options = list(TEMP_OPTIONS)
    # core.hooksPath does not switch off hooks that are defined in Git config.
    for name in _config_hooks(root, "post-index-change"):
        options += ["-c", f"hook.{name}.enabled=false"]
    with tempfile.TemporaryDirectory(prefix=TEMP_PREFIX, dir=parent) as folder:
        copy, objects = Path(folder).resolve() / "index", Path(folder).resolve() / "new"
        objects.mkdir()
        if index.is_file():
            # copy2 keeps the time stamp: Git needs it to notice a file that was
            # changed in the same instant as the index.
            shutil.copy2(index, copy)
        env = {
            "GIT_INDEX_FILE": str(copy),
            "GIT_OBJECT_DIRECTORY": str(objects),
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": os.pathsep.join(stores),
        }
        temp = Staged(env, options)
        proc = _git(root, "add", "--all", temp=temp)
        if proc.returncode != 0 and "sparse-checkout" in proc.stderr:
            # New files outside of a sparse checkout, such as the contract. Git before
            # 2.34 takes them without this option, which it does not know.
            proc = _git(root, "add", "--all", "--sparse", temp=temp)
        if proc.returncode != 0:
            raise GuardError(_add_failure(proc.stderr))
        # Git skips a folder that it cannot open, and still succeeds.
        temp.unread = [
            line.removeprefix("warning: ")
            for line in proc.stderr.splitlines()
            if os.strerror(errno.EACCES) in line
        ]
        yield temp


def changed_files(
    root: Path, base: str | None, temp: Staged | None = None
) -> dict[str, str | None]:
    """Files in the index that differ from base: "mode blob", or None if deleted."""
    output = _out(
        root,
        "diff-index",
        "--cached",
        "--raw",
        "-z",
        "--no-abbrev",
        "--no-renames",
        "--ignore-submodules=none",
        base or _empty_tree(root),
        "--",
        temp=temp,
    )
    fields = output.split("\0")
    files: dict[str, str | None] = {}
    for meta, path in zip(fields[::2], fields[1::2]):
        _, mode, _, blob, status = meta.split(" ")
        files[path] = None if status == "D" else f"{mode} {blob}"
    return files


def _uncovered(root: Path, temp: Staged) -> list[str]:
    """Warn about what the tree id does not show.

    That is what Git cannot read, and changes inside submodules and nested
    repositories, of which a tree id holds only the commit.
    """
    warnings = []
    if temp.unread:
        warnings.append(f"not covered, because unreadable: {_names(temp.unread)}")
    output = _out(
        root, "diff-files", "--raw", "-z", "--ignore-submodules=none", temp=temp
    )
    fields = output.split("\0")
    dirty = [
        path
        for meta, path in zip(fields[::2], fields[1::2])
        if meta.startswith(":160000")
    ]
    if dirty:
        warnings.append(
            "uncommitted changes inside other repositories are not covered: "
            f"{_names(dirty)}; check them there with --repo"
        )
    return warnings


def head_commit(root: Path) -> str | None:
    def find() -> str | None:
        proc = _git(root, "rev-parse", "--verify", "-q", "HEAD^{commit}")
        return proc.stdout.strip() if proc.returncode == 0 else None

    return _remember(("head", str(root)), find)


def first_parent(root: Path, commit: str) -> str | None:
    proc = _git(root, "rev-parse", "--verify", "-q", f"{commit}^1")
    return proc.stdout.strip() if proc.returncode == 0 else None


def _empty_tree(root: Path) -> str:
    return _remember(
        ("empty_tree", str(root)),
        lambda: _out(root, "hash-object", "-t", "tree", os.devnull),
    )


def staged_changes(root: Path, base: str | None) -> list[tuple[str, str]]:
    """(status, path) of what the next commit changes relative to its parent."""

    def find() -> list[tuple[str, str]]:
        output = _out(
            root,
            "diff",
            "--cached",
            base or _empty_tree(root),
            "--name-status",
            "-z",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "--ignore-submodules=none",
        )
        fields = output.split("\0")
        return list(zip(fields[::2], fields[1::2]))

    return _remember(("staged", str(root), base or ""), find)


def open_operation(root: Path) -> str:
    """The Git command that stopped in the middle here and waits for its end: "rebase",
    "am", "cherry-pick", "revert" or "bisect", else "".

    A merge is none, because its commit ends it. Neither is a bisect that is still on
    its branch, because a commit made there stays."""

    def has(ref: str) -> bool:  # not always a file
        return _git(root, "rev-parse", "-q", "--verify", ref).returncode == 0

    folder = _git_path(root, "HEAD").parent
    if (folder / "rebase-apply" / "applying").exists():
        return "am"
    if (folder / "rebase-apply").is_dir() or (folder / "rebase-merge").is_dir():
        return "rebase"
    todo = ""
    with suppress(OSError):  # the rest of several commits
        todo = (folder / "sequencer/todo").read_text(encoding="utf-8", errors="replace")
    if todo.startswith("revert") or has("REVERT_HEAD"):
        return "revert"
    if todo or has("CHERRY_PICK_HEAD"):
        return "cherry-pick"
    if (folder / "BISECT_LOG").exists():
        on_branch = _git(root, "symbolic-ref", "-q", "HEAD").returncode == 0
        return "" if on_branch else "bisect"
    return ""


def merged_code(root: Path) -> list[str]:
    """Code that the other side of an open merge changed and that is not taken as it is.

    Compared with HEAD alone, a merge that drops their change has no change at all.
    """
    theirs = _git(root, "diff", "--name-only", "-z", "HEAD...MERGE_HEAD", "--")
    if theirs.returncode != 0:  # no merge is open, or the histories are unrelated
        return []
    names = set(theirs.stdout.split("\0"))
    differs = [path for _, path in staged_changes(root, "MERGE_HEAD")]
    return [path for path in differs if path in names and is_code(path)]


def clean_merge(root: Path) -> bool:
    """Whether the open merge is staged as Git makes it by itself, without a conflict.

    All code in it then comes from commits that exist already. Documentation and
    contracts can differ.
    """
    try:
        theirs = _git_path(root, "MERGE_HEAD").read_text(encoding="utf-8").split()
    except OSError:
        return False
    if len(theirs) != 1:
        return False
    merged = _git(root, "merge-tree", "--write-tree", "HEAD", theirs[0])
    if merged.returncode != 0:  # a conflict, or a Git before 2.38
        return False
    changes = staged_changes(root, merged.stdout.strip())
    return not any(is_code(path) for _, path in changes)


def is_code(path: str) -> bool:
    name = Path(path)
    if name.name in AGENT_NAMES or _in_skill(name):
        return True
    return not (
        path == DOCS_SOURCE
        or CONTRACT_RE.fullmatch(path)
        or name.suffix.lower() in DOC_SUFFIXES
        or name.name in DOC_NAMES
    )


def _in_skill(path: Path) -> bool:
    """Markdown below a skills/<name>/ folder is read by agents as instructions."""
    markdown = path.suffix.lower() in (".md", ".markdown")
    return markdown and "skills" in path.parts[:-2]


def _config_hooks(root: Path, event: str) -> list[str]:
    """Enabled hooks that `git hook list` reports; [] if none or unsupported."""

    def find() -> list[str]:
        proc = _git(root, "hook", "list", "-z", event)
        if proc.returncode == 0:
            return [
                entry
                for entry in proc.stdout.split("\0")
                if entry and not entry.startswith(("disabled\t", "event-disabled\t"))
            ]
        unsupported = proc.returncode == 129 or "is not a git command" in proc.stderr
        if unsupported or "no hooks found" in proc.stderr:
            return []
        raise GuardError(f"cannot list {event} hooks: {proc.stderr.strip()}")

    return _remember(("config_hooks", str(root), event), find)


def enabled_commit_hooks(root: Path) -> list[str]:
    """Commit-time hooks Git would run: hook-directory files and config hooks."""

    def find() -> list[str]:
        hooks_dir = _git_path(root, "hooks")
        found = []
        for event in COMMIT_HOOKS:
            path = hooks_dir / event
            in_dir = path.is_file() and os.access(path, os.X_OK)
            if in_dir:
                found.append(str(path))
            for name in _config_hooks(root, event):
                if not (in_dir and name == "hook from hookdir"):
                    found.append(f"{event} hook {name!r} from Git config")
        return found

    return _remember(("enabled_hooks", str(root)), find)


def _record_path(root: Path, label: str) -> Path:
    return _git_path(root, f"{GUARD_DIR}/{validate_label(label)}.json")


def load_record(root: Path, label: str) -> dict[str, Any]:
    path = _record_path(root, label)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise GuardError(
            f"no record for label {label!r}; run `record {label}` first (with "
            "--worktree when the work stays uncommitted)"
        ) from None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise GuardError(f"cannot read record {label!r}: {exc}") from None
    if (
        not isinstance(data, dict)
        or data.get("version") != VERSION
        or data.get("label") != label
        or not isinstance(data.get("index_tree"), str)
        or OID_RE.fullmatch(data["index_tree"]) is None
        or not (data.get("head") is None or isinstance(data.get("head"), str))
        or not isinstance(data.get("reviews", {}), dict)
        or not all(isinstance(item, dict) for item in data.get("reviews", {}).values())
        or not isinstance(data.get("rounds", 0), int)
        or not isinstance(data.get("follow_ups", []), list)
        or not all(isinstance(item, str) for item in data.get("follow_ups", []))
        or not isinstance(data.get("task", []), list)
        or not all(isinstance(item, str) for item in data.get("task", []))
        or not isinstance(data.get("snapshot", {}), dict)
        or not isinstance(data.get("approved", {}), dict)
        or not all(_with_trees(data.get(key, [])) for key in EARLIER_KEYS)
        or not _with_trees([data.get("looked", {"tree": ""})])
        or not isinstance(data.get("looked", {}).get("files", {}), dict)
        or not isinstance(data.get("files", {}), dict)
        or not all(
            value is None or isinstance(value, str)
            for value in data.get("files", {}).values()
        )
    ):
        raise GuardError(f"invalid record for label {label!r}: {path}")
    return data


def _with_trees(value: Any) -> bool:
    """Whether this is a list of entries that each name a tree."""
    return isinstance(value, list) and all(
        isinstance(item, dict) and isinstance(item.get("tree"), str) for item in value
    )


def records_of(root: Path, tree: str | None = None) -> dict[str, dict[str, Any]]:
    """Every valid record, by label; with a tree, only those of this content."""
    found = {}
    for path in sorted(_git_path(root, GUARD_DIR).glob("*.json")):
        try:
            record = load_record(root, path.stem)
        except GuardError:
            continue
        if tree in (None, record["index_tree"]):
            found[record["label"]] = record
    return found


def _verdicts(
    named: dict[str, dict[str, Any]], others: dict[str, dict[str, Any]]
) -> dict[str, dict[str, dict[str, Any]]]:
    """All verdicts in the named records, and open findings in the others."""
    reviews = {label: r["reviews"] for label, r in named.items() if r.get("reviews")}
    for label, record in others.items():
        found = {
            reviewer: review
            for reviewer, review in record.get("reviews", {}).items()
            if review.get("verdict") == "changes-requested"
        }
        if found and label not in named:
            reviews[label] = found
    return reviews


def _differing(
    root: Path, record: dict[str, Any], temp: Staged | None = None
) -> list[str]:
    """Files in the index that are not as recorded; [] if that cannot be told."""
    # The tree of a `--worktree` record was never stored, so its files are.
    recorded = record.get("files")
    base = record["index_tree"] if recorded is None else record["head"]
    try:
        current = changed_files(root, base, temp)
    except GuardError:  # Git has removed the recorded tree or commit
        return []
    return sorted({path for path, _ in (recorded or {}).items() ^ current.items()})


def _head_moved(label: str, record: dict[str, Any], head: str | None) -> list[str]:
    if record["head"] == head:
        return []
    return [
        f"HEAD moved since {label!r} was recorded "
        f"({_short(record['head'])} -> {_short(head)})"
    ]


def _write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def _short(oid: str | None) -> str:
    return oid[:12] if oid else "unborn"


def _looked_at(previous: dict[str, Any]) -> dict[str, Any] | None:
    """The newest snapshot that a reviewer has seen, until there is a newer verdict."""
    if not previous.get("reviews") or _skipped(previous):
        return previous.get("looked")
    files = {"files": previous["files"]} if "files" in previous else {}
    return {"tree": previous["index_tree"], **files}


def _reviewed_before(
    root: Path, previous: dict[str, Any], record: dict[str, Any]
) -> list[str]:
    """What a reviewer of the earlier snapshot still has to look at."""
    old, new = previous["tree"], record["index_tree"]
    if old == new:
        return []
    start = f"Tree {old} was already reviewed, so only the changes since then and "
    start += "what they affect need a look"
    if "files" in previous and "files" in record:
        changed = {
            path for path, _ in previous["files"].items() ^ record["files"].items()
        }
        return [f"{start}: {_names(sorted(changed))}."]
    if "files" in previous or "files" in record:
        return []  # the tree of a `--worktree` record was never stored
    if _git(root, "cat-file", "-e", f"{old}^{{tree}}").returncode:
        return []
    return [f"{start}: `git diff {old} {new}`."]


def _changed_paths(snapshot: dict[str, Any]) -> list[str]:
    return [*snapshot["changed"], *snapshot["merge"][1:]]


def _never_answered(previous: dict[str, Any], snapshot: dict[str, Any]) -> list[str]:
    """Ask for a verdict on the earlier snapshot that was given but not stored."""
    before = previous.get("snapshot")
    if not before or not any(map(is_code, _changed_paths(before))):
        return []
    changed = {
        path for path, _ in before["changed"].items() ^ snapshot["changed"].items()
    }
    return [
        f"Tree {previous['index_tree']} had no stored verdict. Did a reviewer answer "
        "about it already? Store that verdict for this tree as it was given; the next "
        "review then covers only the changes since: send it to the same reviewer. "
        f"Changed since: {_names(sorted(changed))}."
    ]


def _contracts_in(
    root: Path, files: dict[str, str | None], temp: Staged | None
) -> dict[str, str]:
    """What a reviewer judges in each contract: all of it except the evidence, which
    is new whenever a check is repeated."""
    found = {}
    for path, blob in files.items():
        if blob is None or not CONTRACT_RE.fullmatch(path):
            continue
        text = _out(root, "cat-file", "blob", blob.partition(" ")[2], temp=temp)
        with suppress(ValueError, TypeError, KeyError, AttributeError):
            contract = json.loads(text)
            for criterion in contract["criteria"]:
                criterion.pop("evidence", None)
            text = json.dumps(contract, sort_keys=True)
        found[path] = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
    return found


def _files_of(root: Path, commit: str | None) -> dict[str, str]:
    """The files of a commit: "mode blob"."""
    listed = _out(root, "ls-tree", "-r", "-z", commit) if commit else ""
    files = {}
    for entry in filter(None, listed.split("\0")):
        meta, _, path = entry.partition("\t")
        mode, _, blob = meta.split(" ")
        files[path] = f"{mode} {blob}"
    return files


def _snapshot(root: Path, head: str | None, temp: Staged | None) -> dict[str, Any]:
    """What the approval of a snapshot covers."""
    files = changed_files(root, head, temp)
    merge = _git(root, "rev-parse", "-q", "--verify", "MERGE_HEAD").stdout.strip()
    return {
        "head": head,
        "changed": files,
        "contracts": _contracts_in(root, files, temp),
        "merge": [merge, *merged_code(root)] if merge else [],
    }


def _skipped(*records: dict[str, Any]) -> list[str]:
    """The words with which the user decided to go on without an approval."""
    found = []
    for record in records:
        still = _findings(record)
        for review in record.get("reviews", {}).values():
            if review.get("verdict") == "skipped":
                words = f'"{review.get("summary")}"'
                if still:
                    words += f", despite the findings of {'; '.join(still)}"
                elif before := review.get("findings"):
                    words += f", without a new look after the findings of {before}"
                found.append(words)
    return found


def _findings(record: dict[str, Any]) -> list[str]:
    return [
        f"{reviewer}: {review.get('summary')}"
        for reviewer, review in record.get("reviews", {}).items()
        if review.get("verdict") == "changes-requested"
    ]


def _joined(*texts: str) -> str:
    """These findings as one text, each of them once."""
    found = [part for text in texts for part in text.split("; ") if part]
    return "; ".join(dict.fromkeys(found))


def _unsettled(record: dict[str, Any]) -> str:
    """Findings that no reviewer has looked at again, also if the user skipped that."""
    reviews = record.get("reviews", {}).values()
    skipped = [said["findings"] for said in reviews if said.get("findings")]
    return _joined(*(_findings(record) or skipped), record.get("findings", ""))


def open_findings(record: dict[str, Any]) -> str:
    """The same, without what the user decided to go on with."""
    decided = record.get("decided") or _skipped(record)
    return "" if decided else _unsettled(record)


def asks_again(record: dict[str, Any]) -> bool:
    """Whether findings of the task are open in a snapshot that needs no review for its
    own files, such as a clean merge. A commit of documentation has no contract."""
    contracts = record.get("snapshot", {}).get("contracts")
    open_ones = record.get("findings") and not record.get("decided")
    return bool(open_ones and contracts)


def _commits_in(root: Path, file: str) -> dict[str, str]:
    """What is remembered about commits. A record knows only the newest one."""
    try:
        found = json.loads(_shared_file(root, file).read_text(encoding="utf-8"))
        return {str(commit): str(words) for commit, words in found.items()}
    except (OSError, ValueError, AttributeError):
        return {}


def _shared_file(root: Path, name: str) -> Path:
    def find() -> Path:
        path = ("rev-parse", "--path-format=absolute", "--git-common-dir")
        return Path(_out(root, *path)) / name

    return _remember(("shared_file", str(root), name), find)


def skipped_commits(root: Path) -> dict[str, str]:
    """The commits that the user wanted without a review, with their words."""
    return _commits_in(root, SKIPPED_FILE)


def _remember_skipped(root: Path, commit: str, records: list[dict[str, Any]]) -> None:
    if not any(record.get("reviews") for record in records):
        return
    with locked(root):
        known = skipped_commits(root)
        words = "; ".join(_skipped(*records))
        if words != known.pop(commit, ""):
            new = {**known, commit: words} if words else known
            newest = dict(list(new.items())[-LIST_MAX:])
            _write_json(_shared_file(root, SKIPPED_FILE), newest)


def checked_commits(root: Path) -> dict[str, str]:
    """The commits that were checked, each with the findings that are open or ""."""
    known = _commits_in(root, CHECKED_FILE)
    known.pop(SINCE, None)
    return known


def watch_commits(root: Path) -> None:
    """Begin to remember checked commits. Nothing is known about those before."""
    if _shared_file(root, CHECKED_FILE).exists():
        return
    with locked(root):
        if not _shared_file(root, CHECKED_FILE).exists():
            _write_json(_shared_file(root, CHECKED_FILE), {SINCE: str(time.time())})


def unchecked_commit(root: Path, commit: str) -> bool:
    """Whether nobody checked this commit, although such a check would be known."""
    known = _commits_in(root, CHECKED_FILE)
    # A rebase keeps this time, and it says the same on every branch.
    written = _git(root, "log", "-1", "--format=%at", commit).stdout.strip()
    try:
        return commit not in known and int(written) >= float(known[SINCE])
    except (KeyError, ValueError):
        return False


def _change_in(root: Path, commit: str) -> str:
    """What a commit changes, without the line numbers and IDs that a rebase changes."""
    options = ("--no-commit-id", "--root", "--no-renames", "--no-ext-diff")
    options += ("--no-textconv", "--binary", "--full-index", ALL_SUBMODULES)
    shown = _git(root, "diff-tree", "-p", *options, commit).stdout
    return re.sub(r"(?m)^(@@|index) .*$", r"\1", shown)


def _same_change(root: Path, old: str, new: str) -> bool:
    if first_parent(root, old) == first_parent(root, new):  # no rebase, but an amend
        trees = _git(root, "rev-parse", f"{old}^{{tree}}", f"{new}^{{tree}}").stdout
        return len(set(trees.split())) == 1
    change = _change_in(root, new)
    return bool(change) and change == _change_in(root, old)


def follow_rewritten(root: Path, commit: str) -> None:
    """Remember for this commit and those after it what is known about the same change
    in an earlier commit, which a rebase or a new message replaced."""
    known = checked_commits(root)

    def written(*which: str) -> dict[str, str]:
        lines = _git(root, "log", "--format=%H %at", *which, "--").stdout.split("\n")
        return dict(line.split() for line in lines if line)

    now = {**written(f"{commit}..HEAD"), **written("-1", commit)}
    new = {name: when for name, when in now.items() if name not in known}
    if not new or not known:
        return
    before = written("--no-walk", "--ignore-missing", *known)
    for name, when in new.items():
        same = [old for old, then in before.items() if then == when and old in known]
        for old in reversed(same):
            if _same_change(root, old, name):
                with locked(root):
                    _note_checked(root, name, known[old])
                break


def _note_checked(
    root: Path, commit: str, findings: str = "", solved: str = ""
) -> None:
    """Only while the records are locked. `solved` are findings about older commits that
    a reviewer has looked at again."""
    before = _commits_in(root, CHECKED_FILE)
    since = before.get(SINCE, str(time.time()))
    parts = set(solved.split("; "))
    known = {
        other: "" if parts.issuperset(words.split("; ")) else words
        for other, words in before.items()
        if other not in (SINCE, commit)
    }
    newest = [*known.items(), (commit, findings)][-CHECKED_MAX:]
    after = {SINCE: since, **dict(newest)}
    if after != before:
        _write_json(_shared_file(root, CHECKED_FILE), after)


def remember_checked(root: Path, commits: Iterable[str]) -> None:
    with locked(root):
        for commit in commits:
            _note_checked(root, commit)


def _solved(record: dict[str, Any]) -> str:
    """The findings of earlier snapshots that the verdicts on this one settle."""
    if not record.get("reviews") or _open_findings(record) or record.get("findings"):
        return ""
    return str(record.get("carried", ""))


def _judge_commit(root: Path, record: dict[str, Any]) -> None:
    """Remember a verdict on what is in a commit already."""
    head, base = head_commit(root), record["head"]
    if head is None:
        return
    which = ("-1", head) if base == head else (f"-{LIST_MAX}", f"{base or ''}..{head}")
    if base is None:
        which = (f"-{LIST_MAX}", head)
    lines = _git(root, "log", "--format=%H %T", *which).stdout.split("\n")
    found = [line.split()[0] for line in lines if line.endswith(record["index_tree"])]
    if not found and base != head:  # rebased, amended or only a part of it
        seen = record.get("snapshot", {}).get("changed", {})
        commits = [line.split()[0] for line in lines if line]
        found = [name for name in commits if _code_in(root, name, seen)]
    findings = "; ".join(_findings(record)) if _open_findings(record) else ""
    for commit in found[:1]:
        if findings or base == commit or commit in checked_commits(root):
            _note_checked(root, commit, findings, _solved(record))


def _code_in(root: Path, commit: str, seen: dict[str, str]) -> bool | None:
    """Whether all code of a commit is as in these files, or None without any."""
    base = first_parent(root, commit) or _empty_tree(root)
    options = ("--name-only", "-z", "--no-renames", ALL_SUBMODULES)
    changed = _out(root, "diff", *options, base, commit)
    code = [path for path in changed.split("\0") if path and is_code(path)]
    if not code:
        return None
    files = _files_of(root, commit)
    return all(path in seen and seen[path] == files.get(path) for path in code)


def reviewed_commit(root: Path, record: dict[str, Any], commit: str) -> bool:
    """Whether all code of this commit was approved as it is there."""
    seen = (_last_approval(record) or {}).get("changed", {})
    return _code_in(root, commit, seen) is not False


def _open_findings(record: dict[str, Any]) -> bool:
    reviews = record.get("reviews", {}).values()
    found = any(review.get("verdict") == "changes-requested" for review in reviews)
    return found and not _skipped(record)


def _last_approval(record: dict[str, Any]) -> dict[str, Any] | None:
    """The newest snapshot without open findings, with the verdicts on it."""
    kept, reviews = record.get("approved"), record.get("reviews")
    if not reviews:
        return kept
    if _open_findings(record):
        return None
    if kept:  # the reviewers saw that one, which can have more files
        return kept
    if "snapshot" not in record:  # recorded by an older version of this script
        return None
    return {**record["snapshot"], "tree": record["index_tree"], "reviews": reviews}


def _approval_holds(
    root: Path, label: str, approved: dict[str, Any], now: dict[str, Any]
) -> bool:
    """Whether all code and contracts of this snapshot were approved as they are.

    While a second label has a finding, or waits for its verdict, each snapshot needs its
    own verdicts. A finding there could otherwise get lost, because each label is
    recorded on its own.
    """
    if any(
        name != label
        and record["head"] in (now["head"], approved["head"])
        and (open_findings(record) or not record.get("reviews") and name != QA_LABEL)
        for name, record in records_of(root).items()
    ):
        return False
    files, seen = now["changed"], approved["changed"]
    code = [path for path in files if is_code(path)]
    if not code or any(path not in seen or seen[path] != files[path] for path in code):
        return False
    contracts = now["contracts"].items()
    if any(approved["contracts"].get(path) != content for path, content in contracts):
        return False
    if now["merge"] and (
        now["merge"] != approved["merge"]
        # A file left out of a merge undoes what the others changed in it.
        or any(is_code(path) and path not in files for path in seen)
    ):
        return False
    if now["head"] != approved["head"]:
        try:  # the same file over a newer one of others would undo their change
            before = _files_of(root, approved["head"])
        except GuardError:  # Git has removed that commit
            return False
        after = _files_of(root, now["head"])
        if any(before.get(path) != after.get(path) for path in code):
            return False
    return True


def _approval_lines(
    root: Path, approved: dict[str, Any], now: dict[str, Any]
) -> list[str]:
    """Say that no new review is needed, and how this differs from what was reviewed."""
    lines = [
        f"The approval of tree {approved['tree']} still applies: all changed code is "
        "as it was reviewed. No new review is needed."
    ]
    seen_as = "Reviewed"
    if _skipped(approved):
        lines = ["The user skipped the review of this code, which still applies."]
        seen_as = "Part of that decision"
    files, seen = now["changed"], approved["changed"]
    committed = _files_of(root, now["head"])
    left = [
        path
        for path, blob in seen.items()
        if is_code(path) and files.get(path, committed.get(path)) != blob
    ]
    if left:
        lines.append(
            f"{seen_as}, but not in this snapshot: {_names(left)}. Does the change need "
            "it? Then add it and record again."
        )
    other = [
        path
        for path, blob in files.items()
        if path not in now["contracts"] and not is_code(path) and seen.get(path) != blob
    ]
    if other:
        lines.append(f"Not reviewed, but no code either: {_names(other)}.")
    return lines


def _keep_for_amend(
    root: Path, parent: str | None, records: dict[str, dict[str, Any]]
) -> list[str]:
    """Keep the approval of the commit that an amend replaces, while the code is the
    same. `record` compares with that commit itself and not with its parent."""
    lines = []
    now = _snapshot(root, parent, None)
    for label, record in records.items():
        approved = record.get("approved")
        if record.get("reviews") or not approved or open_findings(record):
            continue
        if _approval_holds(root, label, approved, now):
            record["reviews"] = approved["reviews"]
            lines += _approval_lines(root, approved, now)
    return lines


def _unseen_by_amend(
    root: Path, head: str | None, records: dict[str, dict[str, Any]]
) -> list[str]:
    """Refuse an approval of only what is staged when nobody reviewed the code of the
    commit that the amend replaces."""
    only_staged = [
        label
        for label, record in records.items()
        if record.get("reviews") and record.get("amends") != head
    ]
    if not head or not only_staged or head in checked_commits(root):
        return []
    if _code_in(root, head, {}) is None:
        return []
    return [
        f"nobody reviewed the code of {_short(head)}, which the amend replaces, and the "
        f"{label!r} approval is only about what is staged: run `record {label} --amend` "
        "and give the reviewer the diff that it names"
        for label in only_staged
    ]


def _follow_ups(records: Iterable[dict[str, Any]]) -> list[str]:
    """What reviewers noted without blocking."""
    noted = (text for record in records for text in record.get("follow_ups", []))
    return list(dict.fromkeys(noted))


def _follow_up_lines(found: list[str]) -> list[str]:
    """For the end of a task, because only the final answer needs them."""
    if not found:
        return []
    return [
        "Follow-ups that did not block; list them in the final answer: "
        + "; ".join(found)
    ]


def _task_of(record: dict[str, Any]) -> set[str]:
    """The contracts that the task of a record had until then."""
    contracts = record.get("snapshot", {}).get("contracts", {})
    return set(record.get("task", contracts))


def _goes_on(previous: dict[str, Any], snapshot: dict[str, Any], kept: bool) -> bool:
    """Whether a snapshot belongs to the same task as the record before it.

    `kept`: there was no commit in between, or the approval still applies. Then a
    contract that the task did not have begins another one, but not while findings are
    open: it would be a way around them. Without a contract nobody can tell, so it
    counts as the same task. After a commit, a task goes on when its contract changes
    again, or when the commit itself is recorded for a review.
    """
    known, now = _task_of(previous), set(snapshot["contracts"])
    if not kept:
        return bool(known & now) or not snapshot["changed"]
    return not known or now <= known or bool(_unsettled(previous))


def _unfinished(root: Path, contracts: Iterable[str]) -> bool:
    """Whether next_step.py leads a task with one of these contracts and has not yet
    given its last step, which names the follow-ups."""
    for contract in contracts:
        path = _git_path(root, f"{NEXT_DIR}/{Path(contract).name}")
        with suppress(OSError, ValueError, LookupError, TypeError):
            if json.loads(path.read_text(encoding="utf-8"))["step"][0] != "done":
                return True
    return False


def _missing_checks(root: Path, commit: str | None) -> tuple[dict[str, Any], list[str]]:
    """Basic checks that the project lacks, and what to do about them.

    This is only a reminder: whatever happens here, it blocks nothing.
    """
    missing, no_secret_scan, lines = None, True, []
    try:
        scan = runpy.run_path(str(SCAN_SCRIPT))
        missing, no_secret_scan = scan["find_missing_checks"](root)
        declined = scan["is_declined"]
        if declined(root, "secret scan"):
            no_secret_scan = not declined(root, PUSH_LOOK)
    except (Exception, SystemExit) as exc:
        lines = [f"Note: did not look for missing checks: {type(exc).__name__}"]
    if missing:
        ask = "do not ask about it now."
        if commit:
            ask = (
                "if a push follows and the user was not yet asked, ask once before it "
                "whether to add them (ENGINEERING.md, Basic checks of a repository). "
                "Skip the question when nobody can answer or the repository belongs to "
                "others."
            )
        lines = [
            f"Note: the project lacks these basic checks: {', '.join(missing)}. Say so "
            f"in the final answer; {ask}"
        ]
    data: dict[str, Any] = {"missing_checks": missing}
    if commit:
        look = PUSH_SCAN.format(_short(commit)) if no_secret_scan else None
        data["before_push"] = look
        lines += [f"{SCAN_NOTE}{look}"] if look else []
    return data, lines


def cmd_record(
    root: Path, label: str, worktree: bool = False, amend: bool = False
) -> Result:
    validate_label(label)
    _refuse_unmerged(root)
    head = head_commit(root)
    if amend and head is None:
        raise GuardError("--amend needs an existing commit")
    base = first_parent(root, "HEAD") if amend else head
    record: dict[str, Any] = {
        "version": VERSION,
        "label": label,
        "head": head,
        "time": datetime.now().astimezone().replace(microsecond=0).isoformat(),
    }
    warnings: list[str] = []
    if worktree:
        with staged_copy(root) as temp:
            tree = index_tree(root, temp)
            snapshot = _snapshot(root, head, temp)
            record["files"] = snapshot["changed"]
            warnings = _uncovered(root, temp)
    else:
        tree = index_tree(root)
        snapshot = _snapshot(root, base, None)
    if amend:
        record["amends"] = head
    record["index_tree"] = tree
    kind = "files as they are, tree" if worktree else "index tree"
    lines = [f"Recorded {label!r}: {kind} {tree} (HEAD {_short(head)})."]
    with locked(root):
        reviewed = _take_over(root, record, snapshot, lines)
        # Without code, or for a merge as Git made it, nobody has to review this.
        changed = _changed_paths(snapshot)
        if asks_again({**record, "snapshot": snapshot}):
            reviewed = False
        elif changed and not any(map(is_code, changed)):
            reviewed = True
        elif not worktree and clean_merge(root):
            reviewed = True
        _write_json(_record_path(root, label), {**record, "snapshot": snapshot})
    if not reviewed and "findings" in record:
        lines.append(
            "Findings that are open until a reviewer has looked again; name them to the "
            f"reviewer: {record['findings']}"
        )
    if worktree:
        # `:/` lists the whole repository from any folder.
        how = "`git diff HEAD`, and new files from `git ls-files -o --exclude-standard :/`"
        if head is None:
            how = "all of `git ls-files -co --exclude-standard :/`"
        listed = _out(root, "ls-files", "-o", "--exclude-standard", "-z")
        new = list(filter(None, listed.split("\0")))
        if new:
            lines.append(
                f"New files: {_names(new)}. If a check only generated one of them, "
                "delete it and record again; a file of the user stays."
            )
        if not reviewed:
            lines.append(
                f"The reviewer must confirm reviewing tree {tree}: the files as they "
                f"are ({how}). `{TREE_CMD} {label}` shows whether they are "
                "still that tree."
            )
        lines.append(
            f"Change nothing until `finish {label}`; after a change, record again."
        )
    elif amend and not reviewed:
        lines.append(
            f"The reviewer must confirm reviewing exactly tree {tree} (`git diff "
            f"{base or _empty_tree(root)} {tree}`): all code of the commit that the amend "
            "replaces, and what is staged now."
        )
    elif not reviewed:
        other = f", or `git diff HEAD {tree}`" if head else ""
        lines.append(
            f"The reviewer must confirm reviewing exactly tree {tree} "
            f"(`git diff --cached`{other})."
        )
    return Result(0, {**_shown(record), "warnings": warnings}, lines, warnings)


def cmd_tree(root: Path, label: str) -> Result:
    """Name the tree of the files as they are, and compare it with the record."""
    validate_label(label)
    _refuse_unmerged(root)
    record, changed = None, []
    with staged_copy(root) as temp:
        tree = index_tree(root, temp)
        warnings = _uncovered(root, temp)
        with suppress(GuardError):
            record = load_record(root, label)
        same = record is not None and record["index_tree"] == tree
        if record and not same:
            changed = _differing(root, record, temp)
    line = f"There is no valid {label!r} record to compare it with."
    if same:
        line = f"That is the tree of the {label!r} record."
    elif record:
        names = f" (different: {_names(changed)})" if changed else ""
        line = f"The {label!r} record has another tree: {record['index_tree']}{names}."
    data = {
        "ok": True,
        "index_tree": tree,
        "recorded": {label: record["index_tree"]} if record else {},
        "same": same,
        "changed_since_record": changed,
        "warnings": warnings,
    }
    return Result(0, data, [f"Files as they are: tree {tree}", line], warnings)


def _shown(record: dict[str, Any]) -> dict[str, Any]:
    """A record as JSON output, without the lists for the next record."""
    own = ("snapshot", "approved", "task", "carried", "decided", "looked")
    return {"ok": True, **{k: v for k, v in record.items() if k not in own}}


def _take_over(
    root: Path, record: dict[str, Any], snapshot: dict[str, Any], lines: list[str]
) -> bool:
    """Keep what still applies of the previous record. Return whether it is reviewed."""
    label, tree, head = record["label"], record["index_tree"], record["head"]
    try:
        previous = load_record(root, label)
    except GuardError:
        return False
    same_head = previous["head"] == head
    approved = _last_approval(previous)
    if approved:
        record["approved"] = approved
    if previous["index_tree"] != tree:
        lines.append(
            f"Replaced the previous {label!r} record (tree {previous['index_tree']})."
        )
    same = previous["index_tree"] == tree and same_head
    # A review of only what was staged did not see the commit that an amend replaces.
    same = same and record.get("amends") in (None, previous.get("amends"))
    if same and previous.get("reviews"):
        record["reviews"] = previous["reviews"]
        lines.append("Same snapshot: its verdicts still apply.")
    elif approved and _approval_holds(root, label, approved, snapshot):
        record["reviews"] = approved["reviews"]
        lines += _approval_lines(root, approved, snapshot)
    kept = same_head or "reviews" in record
    goes_on = _goes_on(previous, snapshot, kept)
    if goes_on:
        _keep_earlier(record, previous)
    if kept and goes_on and "rounds" in previous:
        record["rounds"] = previous["rounds"]
    noted, known = previous.get("follow_ups"), _task_of(previous)
    if noted and goes_on:
        record["follow_ups"] = noted
    elif noted and _unfinished(root, known):
        lines.append(
            "Follow-ups of an earlier task that did not come to its last step; list "
            f"them in the final answer too: {'; '.join(noted)}"
        )
    record["task"] = sorted({*snapshot["contracts"], *(known if goes_on else ())})
    before = "" if "reviews" in record else _unsettled(previous)
    if carried := _joined(previous.get("carried", ""), before) if goes_on else "":
        record["carried"] = carried  # what the next approval settles
    if before and goes_on:
        record["findings"] = before  # until a reviewer has looked at the fixes
        if not open_findings(previous):
            record["decided"] = True  # by the user: only named to the next reviewer
    elif before and open_findings(previous):
        lines.append(
            "Findings of an earlier task, which nobody has looked at again; solve them "
            f"or name them in the final answer: {before}"
        )
    if same_head and (looked := _looked_at(previous)) and "reviews" not in record:
        lines += _reviewed_before(root, looked, record)
        record["looked"] = looked
        if _open_findings(previous):
            record["rounds"] = record.get("rounds", 0) + 1
    unanswered = previous["index_tree"] != tree and not previous.get("reviews")
    if same_head and unanswered and "reviews" not in record:
        lines += _never_answered(previous, snapshot)
    return "reviews" in record


def _keep_earlier(record: dict[str, Any], previous: dict[str, Any]) -> None:
    """Keep the trees that the task recorded before, newest first, so that a verdict on
    one of them can still be stored, and the verdicts stored so."""
    last: dict[str, Any] = {
        "tree": previous["index_tree"],
        "head": previous["head"],
        "time": previous.get("time"),
    }
    earlier: dict[str, dict[str, Any]] = {}
    for entry in (last, *previous.get("earlier", [])):
        if entry["tree"] != record["index_tree"]:
            earlier.setdefault(entry["tree"], entry)
    if earlier:
        record["earlier"] = list(earlier.values())[:EARLIER_MAX]
    if previous.get("earlier_reviews"):
        record["earlier_reviews"] = previous["earlier_reviews"]


def _one_line(value: str, what: str) -> str:
    text = value.strip()
    if not text or len(text) > TEXT_MAX or not text.isprintable():
        long = f"; this one has {len(text)}" if len(text) > TEXT_MAX else ""
        raise GuardError(f"{what} must be one line of 1 to {TEXT_MAX} characters{long}")
    return text


def cmd_review(
    root: Path,
    label: str,
    tree: str,
    reviewer: str,
    verdict: str,
    summary: str,
    follow_ups: Iterable[str] = (),
) -> Result:
    """Store a reviewer's verdict on the recorded tree, or on one that the record of this
    task had before.

    Each reviewer has one current verdict. It ends an earlier `verify`. Follow-ups
    do not block; they add up in the record for as long as its task goes on.
    """
    record = load_record(root, label)
    approved = record.get("approved", {})
    earlier = tree != record["index_tree"]
    reviewer = _one_line(reviewer, "--reviewer")
    summary = _one_line(summary, "--summary")
    noted = [_one_line(text, "--follow-up") for text in follow_ups]
    if noted:
        known = record.get("follow_ups", [])
        record["follow_ups"] = list(dict.fromkeys([*known, *noted]))
    # An approval that still applies is one of an earlier tree. Then so is a finding.
    if earlier and not (tree == approved.get("tree") and "reviews" in record):
        return _review_earlier(root, record, tree, reviewer, verdict, summary)
    record.pop("parent", None)
    if not earlier or verdict == "changes-requested":
        record.pop("approved", None)  # the reviewer saw this snapshot
    if verdict != "skipped" and _skipped(record):  # now somebody did look at it
        record["reviews"] = {
            name: said
            for name, said in record["reviews"].items()
            if said.get("verdict") != "skipped"
        }
    said = {"verdict": verdict, "summary": summary, "time": _now(), "tree": tree}
    before, decided = record.pop("findings", None), record.pop("decided", False)
    if verdict == "skipped" and before:
        said["findings"] = before
    elif verdict == "changes-requested" and before and not decided:
        record["findings"] = before  # this one does not say that they are solved
    record.setdefault("reviews", {})[reviewer] = said
    if "approved" in record:
        record["approved"]["reviews"] = record["reviews"]
    _write_json(_record_path(root, label), record)
    _judge_commit(root, record)
    lines = [f"Review of {label!r} tree {tree} by {reviewer}: {verdict}."]
    if verdict == "skipped":
        lines.append("Say in the final answer that this was not reviewed.")
    elif verdict != "approved":
        if record.get("rounds", 0) >= MAX_FIX_ROUNDS:
            lines.append(
                f"Still open after {record['rounds']} rounds of fixes: stop patching. "
                "Choose a simpler approach, or take this part out, set its criterion "
                "to `blocked` and tell the user."
            )
        else:
            lines.append("Fix what blocks and nothing else, then record again.")
        lines += _end_kept(root, label, record["head"])
    return Result(0, _shown(record), lines)


def _end_kept(root: Path, label: str, head: str | None) -> list[str]:
    """A finding under this label ends the approvals that other labels kept for a later
    tree: nobody who gave them knew it."""
    ended = []
    for name, record in records_of(root).items():
        seen = record.get("approved", {}).get("tree")
        kept = record.get("reviews") and seen not in (None, record["index_tree"])
        if name != label and record["head"] == head and kept:
            record = {k: v for k, v in record.items() if k not in ("reviews", "parent")}
            _write_json(_record_path(root, name), record)
            ended.append(
                f"The approval that the {name!r} record kept no longer counts: its "
                "reviewers did not know this finding."
            )
    return ended


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _given_after(
    record: dict[str, Any], reviews: dict[str, Any], reviewer: str, tree: str
) -> bool:
    """Whether the reviewer's verdict in the record is about the recorded tree, or about
    one newer than `tree`. A verdict that an approval carried over can be older."""
    order = [record["index_tree"], *(entry["tree"] for entry in record["earlier"])]
    given = reviews.get(reviewer, {}).get("tree")
    return given in order and order.index(given) < order.index(tree)


def _review_earlier(
    root: Path,
    record: dict[str, Any],
    tree: str,
    reviewer: str,
    verdict: str,
    summary: str,
) -> Result:
    """Store a verdict on a tree that the record had before, marked as earlier. Its
    finding is open until a reviewer has looked at the recorded tree."""
    label, now = record["label"], record["index_tree"]
    if tree not in {entry["tree"] for entry in record.get("earlier", [])}:
        raise GuardError(
            f"the review covers tree {tree}, but {label!r} records {now} and had no "
            "such tree before in this task; review the recorded tree"
        )
    if verdict == "skipped":
        raise GuardError(
            f"the user decides about the files as they are: store that for tree {now}"
        )
    said = {"verdict": verdict, "summary": summary, "time": _now()}
    record.setdefault("earlier_reviews", []).append(
        {"tree": tree, "reviewer": reviewer, **said}
    )
    lines = [
        f"Stored for earlier tree {tree}, marked as earlier; tree {now} needs its own "
        "verdict."
    ]
    current = record.get("reviews", {})
    if verdict == "changes-requested" and _given_after(record, current, reviewer, tree):
        lines.append(f"{reviewer} has a verdict on a newer tree already, which counts.")
    elif verdict == "changes-requested":
        finding = f"{reviewer}: {summary}"
        record["findings"] = _joined(record.get("findings", ""), finding)
        record["carried"] = _joined(record.get("carried", ""), finding)
        record["rounds"] = record.get("rounds", 0) + 1  # the tree now is the fix
        for key in ("reviews", "approved", "parent", "decided"):
            record.pop(key, None)
        if current:
            lines.append(
                f"The verdicts on tree {now} of {', '.join(current)} no longer "
                "count: they did not know this finding."
            )
        lines.append(
            f"The finding is open until a reviewer has looked at tree {now}; name it "
            f"to them: {record['findings']}"
        )
        lines += _end_kept(root, label, record["head"])
    looked = {"tree": tree}
    if not record.get("reviews") and (left := _reviewed_before(root, looked, record)):
        record["looked"] = looked
        lines += left
    _write_json(_record_path(root, label), record)
    return Result(0, _shown(record), lines)


def _check_review(
    current: str,
    reviews: dict[str, dict[str, dict[str, Any]]],
    exception: str | None = None,
    subject: str = "staged code",
) -> tuple[list[str], list[str], list[str]]:
    """Return (output lines, errors, warnings) for the verdicts on this tree."""
    lines, errors, warnings = [], [], []
    for words in _skipped(*({"reviews": found} for found in reviews.values())):
        warnings.append(f"NOT REVIEWED, because the user decided so: {words}")
        exception = exception or "to go on without an approval"
    verdicts = [
        (label, reviewer, review)
        for label, by_reviewer in reviews.items()
        for reviewer, review in by_reviewer.items()
    ]
    for label, reviewer, review in verdicts:
        said = f"{reviewer}: {review.get('summary')}"
        if review.get("verdict") == "approved":
            lines.append(f"Approved in the {label!r} record by {said}")
        elif review.get("verdict") == "skipped":
            continue
        elif exception is None:
            errors.append(f"unresolved review findings in {label!r} by {said}")
        else:
            warnings.append(
                f"unresolved review findings in {label!r} by {said}; "
                f"user-authorized exception: {exception}"
            )
    if not reviews:
        errors.append(
            f"{subject} has no review verdict for tree {current}: have a reviewer "
            "other than the implementer check it, then run `review`; only the user can "
            "decide to skip it"
        )
    return lines, errors, warnings


_CONTRACTS: dict[str, dict[str, Any]] = {}


def _contract_report(root: Path, slug: str, staged: bool = True) -> dict[str, Any]:
    """`contract.py report --json`; an "error" key means no report."""
    if not CONTRACT_SCRIPT.is_file():
        return {"ok": False, "error": f"contract checker not found: {CONTRACT_SCRIPT}"}
    out, err = io.StringIO(), io.StringIO()
    try:
        with redirect_stdout(out), redirect_stderr(err):
            if CONTRACT_SCRIPT == REAL_CONTRACT:
                module = _CONTRACTS.get(str(CONTRACT_SCRIPT))
                if module is None:
                    module = _CONTRACTS[str(CONTRACT_SCRIPT)] = runpy.run_path(
                        str(CONTRACT_SCRIPT)
                    )
                code = module["main"](
                    [
                        "--repo",
                        str(root),
                        "report",
                        slug,
                        *(["--staged"] if staged else []),
                        "--json",
                    ]
                )
            else:
                try:
                    runpy.run_path(str(CONTRACT_SCRIPT), run_name="__main__")
                    code = 0
                except SystemExit as exc:
                    code = exc.code if isinstance(exc.code, int) else 1
    except (Exception, SystemExit) as exc:
        return {"ok": False, "error": f"contract checker failed: {exc}"}
    try:
        data = json.loads(out.getvalue())
    except json.JSONDecodeError:
        data = None
    if not isinstance(data, dict) or ("error" not in data and "markdown" not in data):
        detail = err.getvalue().strip() or f"exit {code}"
        return {"ok": False, "error": f"contract checker failed: {detail}"}
    data["ok"] = code == 0 and data.get("ok") is True
    return data


def _why_open(report: dict[str, Any]) -> str:
    """For example " (open: c1 (pending); r3 has no criterion)"."""
    statuses = {c["id"]: c["status"] for c in report.get("criteria", [])}
    open_items = ", ".join(f"{i} ({statuses.get(i)})" for i in report["open"])
    reasons = [f"open: {open_items}"] if open_items else []
    reasons += report.get("gaps", [])
    return f" ({'; '.join(reasons)})" if reasons else ""


def _only_parts_blocked(report: dict[str, Any]) -> bool:
    """Whether only parts of the request wait for the user. A blocked check of the
    project or a documented rule still needs an exception."""
    waiting = [c for c in report.get("criteria", []) if c["id"] in report["open"]]
    return bool(report.get("only_blocked")) and all(
        re.fullmatch(r"r\d+(\s*,\s*r\d+)*", c.get("for", "")) for c in waiting
    )


def _check_contract(
    root: Path,
    slug: str,
    base: str | None,
    exception: str | None = None,
    temp: Staged | None = None,
) -> tuple[dict[str, Any], list[str], list[str], list[str]]:
    """Return (report data, output lines, errors, warnings).

    With a temporary index (`finish`) this checks the contract file as it is, and
    blocked criteria do not count as a failure when nothing else is open.
    """
    report = _contract_report(root, slug, staged=temp is None)
    if "error" in report:
        return report, [], [f"contract {slug!r}: {report['error']}"], []
    title = "Staged contract report:" if temp is None else "Contract report:"
    lines = [title, report["markdown"]]
    warnings = [w.removeprefix("warning: ") for w in report.get("warnings", [])]
    errors = []
    path = report["path"]
    blob = ("rev-parse", "--verify", "-q")
    now = _git(root, *blob, f":{path}", temp=temp).stdout.strip()
    before = _git(root, *blob, f"{base}:{path}").stdout.strip()
    if base and now and now == before:
        subject = f"the staged {path}" if temp is None else path
        errors.append(
            f"{subject} is unchanged from the previous commit, so it does "
            "not cover this change: update its criteria and evidence, or use this "
            "task's contract; after a merge or follow-up change, repeat the checks whose "
            "files changed (`contract.py run <slug> --again`) and name the new state in "
            "the evidence"
        )
    if not report["ok"] and not (temp is not None and report.get("only_blocked")):
        where = " in the staged snapshot" if temp is None else ""
        problem = f"contract {slug!r} is not done{where}{_why_open(report)}"
        if _only_parts_blocked(report):
            warnings.append(f"{problem}; say in the final answer what is missing")
        elif exception is None:
            errors.append(problem)
        else:
            warnings.append(f"{problem}; user-authorized exception: {exception}")
    return report, lines, errors, warnings


def _other_contracts(
    root: Path, changes: list[tuple[str, str]], reports: list[dict[str, Any]]
) -> list[str]:
    """Warn about staged contracts that were not named and are open or invalid."""
    paths = {report.get("path") for report in reports}
    errors = {report.get("error") for report in reports}
    others = [
        path
        for status, path in changes
        if status != "D" and CONTRACT_RE.fullmatch(path) and path not in paths
    ]
    warnings = []
    for path in others[:LIST_MAX]:
        report = _contract_report(root, Path(path).name)
        if "error" not in report and not report["ok"]:
            warnings.append(
                f"this commit also contains {path}, which is not done"
                f"{_why_open(report)}; if it belongs to this work, finish it and add "
                "--contract for it"
            )
        elif "error" in report and report["error"] not in errors:
            warnings.append(
                f"this commit also contains {path}, which cannot be checked: "
                f"{report['error']}"
            )
    if len(others) > LIST_MAX:
        warnings.append(f"{len(others) - LIST_MAX} more staged contracts not checked")
    return warnings


def _plain_slug(name: str) -> str:
    """The slug of a contract that is named by its slug or its file."""
    return re.sub(r"^\d{4}-\d{2}-\d{2}-|\.json$", "", Path(name).name)


def _excepted(slug: str, contracts: list[str], reason: str) -> bool:
    """Whether the user's exception is for this contract. With several contracts, its
    text has to say for which ones."""
    if len(set(map(_plain_slug, contracts))) < 2:
        return True
    name = re.escape(_plain_slug(slug))
    return re.search(rf"(?<![\w-]){name}(?![\w-])", reason) is not None


def _need_reason(option: str, value: str | None) -> None:
    if value is not None and not value.strip():
        raise GuardError(f"{option} needs a non-empty reason")


def cmd_verify(
    root: Path,
    labels: list[str],
    contracts: list[str],
    no_contract: str | None,
    hooks_checked: str | None,
    contract_exception: str | None = None,
    review_exception: str | None = None,
    amend: str | None = None,
) -> Result:
    for label in labels:
        validate_label(label)
    _need_reason("--no-contract", no_contract)
    _need_reason("--hooks-checked", hooks_checked)
    _need_reason("--contract-exception", contract_exception)
    _need_reason("--review-exception", review_exception)
    _need_reason("--amend", amend)
    if contract_exception is not None and not contracts:
        raise GuardError("--contract-exception needs --contract")
    errors: list[str] = []
    warnings: list[str] = []
    lines: list[str] = []
    unmerged = unmerged_paths(root)
    current = None
    if unmerged:
        errors.append(f"unmerged index entries: {_names(unmerged)}")
    else:
        current = index_tree(root)
        lines.append(f"Index tree: {current}")
    head = head_commit(root)
    if amend is not None and head is None:
        raise GuardError("--amend needs an existing commit")
    parent = first_parent(root, "HEAD") if amend is not None else head
    changes = [] if unmerged else staged_changes(root, parent)
    staged = [f"{status} {path}" for status, path in changes]
    code = [path for _, path in changes if is_code(path)]
    merged = [] if unmerged else [p for p in merged_code(root) if p not in code]
    if not unmerged and not changes and not _git_path(root, "MERGE_HEAD").exists():
        errors.append("nothing is staged to commit")
    if amend is not None:
        warnings.append(f"the commit will replace HEAD {_short(head)}: {amend}")
    records = {}
    recorded = {}
    reviews: dict[str, dict[str, dict[str, Any]]] = {}
    for label in labels:
        try:
            record = load_record(root, label)
        except GuardError as exc:
            errors.append(str(exc))
            continue
        recorded[label] = record["index_tree"]
        # Only a `verify` that passes now may vouch for the next commit.
        if record.pop("parent", None) is not None:
            _write_json(_record_path(root, label), record)
        if current is not None and record["index_tree"] != current:
            differing = _differing(root, record)
            names = f" (different: {_names(differing)})" if differing else ""
            errors.append(
                f"index tree differs from the {label!r} record "
                f"({record['index_tree']}): the staged snapshot changed after it "
                f"was recorded{names}; re-record it and repeat that review or QA"
            )
        elif current is not None:
            lines.append(f"Matches the {label!r} record.")
            records[label] = record
        warnings += _head_moved(label, record, head)

    if current is not None:
        if amend is not None:
            errors += _unseen_by_amend(root, head, records)
            lines += _keep_for_amend(root, parent, records)
        same = records_of(root, current)
        others = {name: r for name, r in same.items() if r["head"] == head}
        reviews = _verdicts(records, others)
    again = any(map(asks_again, records.values()))
    clean = not reviews and not again and (code or merged)
    if current is not None and clean and clean_merge(root):
        lines.append(
            "A merge without conflicts, staged as Git makes it: it has no code of its "
            "own, so it needs no review."
        )
    elif current is not None and (code or merged or reviews or again):
        review_lines, review_errors, review_warnings = _check_review(
            current, reviews, review_exception
        )
        lines += review_lines
        errors += review_errors
        warnings += review_warnings

    contract_data: dict[str, Any] | None = None
    reports = []
    for slug in dict.fromkeys(contracts):
        exception = contract_exception
        if exception is not None and not _excepted(slug, contracts, exception):
            exception = None
        report, report_lines, report_errors, report_warnings = _check_contract(
            root, slug, parent, exception
        )
        if any(report.get("path", "") == other.get("path") for other in reports):
            continue  # the same contract under another name
        unnamed = contract_exception is not None and exception is None
        not_done = f"contract {slug!r} is not done"
        if unnamed and any(error.startswith(not_done) for error in report_errors):
            report_errors.append(
                f"--contract-exception does not name {slug}: with several contracts, "
                f'say for which ones it is, such as "{slug}: <reason>"'
            )
        reports.append({"slug": slug, "exception": exception, **report})
        lines += report_lines
        errors += report_errors
        warnings += report_warnings
    if len(reports) == 1:
        contract_data = reports[0]
    warnings += _other_contracts(root, changes, reports)
    if no_contract is not None:
        if merged:
            errors.append(
                "the open merge changes or leaves out code of others, which needs a "
                f"contract: {_names(merged)}"
            )
        elif code:
            errors.append(
                "--no-contract is only for commits without code or agent "
                f"instructions; staged code: {_names(code)}"
            )
        contract_data = {"slug": None, "reason": no_contract, "staged": staged}
        lines.append(f"No contract: {no_contract}")
        lines.append(f"Staged changes ({len(staged)}):")
        lines += [f"  {status} {_quoted(path)}" for status, path in changes[:LIST_MAX]]
        if len(staged) > LIST_MAX:
            lines.append(f"  ... {len(staged) - LIST_MAX} more")

    hooks = enabled_commit_hooks(root)
    if hooks and hooks_checked is None:
        errors.append(
            "enabled commit-time hooks can change the committed snapshot: "
            f"{', '.join(hooks)}; inspect them, then rerun with --hooks-checked REASON"
        )
    elif hooks:
        warnings.append(
            f"enabled commit-time hooks: {', '.join(hooks)}; checked: {hooks_checked}"
        )

    ok = not errors
    lines += [f"FAILED: {error}" for error in errors]
    if ok:
        for label, record in records.items():
            _write_json(_record_path(root, label), {**record, "parent": parent or ""})
        command = "git commit --amend" if amend is not None else "git commit"
        forbidden = "" if amend is not None else "--amend, "
        lines.append(
            f"OK: commit now with plain `{command}` (no -a, paths, --include, "
            f"--only, {forbidden}or --no-verify), then run `check-commit "
            f"{' '.join(labels)}`."
        )
    else:
        lines.append("BLOCKED: do not commit.")
    data = {
        "ok": ok,
        "index_tree": current,
        "head": head,
        "recorded": recorded,
        "reviews": reviews,
        "contract": contract_data,
        "contracts": reports,
        "follow_ups": _follow_ups(records.values()),
        "hooks": hooks,
        "errors": errors,
        "warnings": warnings,
    }
    return Result(0 if ok else 1, data, lines, warnings)


def _contracts_since_head(files: dict[str, str | None], code: list[str]) -> list[str]:
    """Names of the contracts that are new or changed since HEAD."""
    names = [
        Path(path).name
        for path, blob in files.items()
        if blob is not None and CONTRACT_RE.fullmatch(path)
    ]
    if names:
        return sorted(names)
    advice = "name this task's contract with --contract, or create it"
    if not code:
        advice += '; without changed code, --no-contract "<reason>" is enough'
    raise GuardError(f"no contract is new or changed since HEAD: {advice}")


def cmd_finish(
    root: Path, label: str, contract: str | None, no_contract: str | None
) -> Result:
    """The final check of work that stays uncommitted."""
    validate_label(label)
    _need_reason("--no-contract", no_contract)
    _refuse_unmerged(root)
    with staged_copy(root) as temp:
        return _finish(root, temp, label, contract, no_contract)


def _finish(
    root: Path,
    temp: Staged,
    label: str,
    contract: str | None,
    no_contract: str | None,
) -> Result:
    head = head_commit(root)
    tree = index_tree(root, temp)
    files = changed_files(root, head, temp)
    warnings = _uncovered(root, temp)
    if not files:
        raise GuardError(
            "nothing is uncommitted, so `finish` has nothing to check: committed work "
            "is checked by `verify` before and `check-commit` after the commit"
            + "".join(f"; {warning}" for warning in warnings)
        )
    code = [path for path in files if is_code(path)]
    try:
        record = load_record(root, label)
    except GuardError as exc:
        raise GuardError(f"{exc}; note: {GATE_HINT}") from None
    lines, errors, changed = [f"Files as they are: tree {tree}"], [], []
    reviews: dict[str, dict[str, dict[str, Any]]] = {}
    if record["index_tree"] != tree:
        changed = _differing(root, record, temp)
        errors.append(
            f"files changed since the {label!r} record: "
            f"{_names(changed) or 'unknown'}; delete new files that only a check "
            "generated and run `finish` again; after any other change, run "
            f"`record {label} --worktree` again and repeat the review"
        )
    else:
        lines.append(f"Matches the {label!r} record.")
        reviews = _verdicts({label: record}, records_of(root, tree))
        if code or reviews or asks_again(record):
            review_lines, review_errors, review_warnings = _check_review(
                tree, reviews, subject="changed code"
            )
            lines += review_lines
            errors += review_errors
            warnings += review_warnings
    warnings += _head_moved(label, record, head)

    contract_data: dict[str, Any] | None = None
    contracts: list[dict[str, Any]] = []
    blocked: list[str] = []
    if no_contract is not None:
        if code:
            errors.append(
                "--no-contract is only for work without code or agent "
                f"instructions; changed code: {_names(code)}; if this task changed "
                "none of it, `finish` does not apply: leave these files alone and "
                "say in the final answer that they were already changed"
            )
        contract_data = {"slug": None, "reason": no_contract}
        lines += [f"No contract: {no_contract}", f"Changed files: {_names(files)}"]
    else:
        try:
            slugs = [contract] if contract else _contracts_since_head(files, code)
        except GuardError as exc:
            slugs = []
            errors.append(str(exc))
        # Work of earlier tasks can still be uncommitted: then all must be done.
        for slug in slugs:
            report, report_lines, report_errors, report_warnings = _check_contract(
                root, slug, head, temp=temp
            )
            contracts.append({"slug": slug, **report})
            if report.get("only_blocked"):
                of = f" of {slug}" if len(slugs) > 1 else ""
                blocked += [f"{criterion}{of}" for criterion in report["open"]]
            lines += report_lines
            if len(slugs) > 1:
                advice = "if it belongs to other work, name this task's contract with"
                report_errors = [f"{e}; {advice} --contract" for e in report_errors]
            errors += report_errors
            warnings += report_warnings
        contract_data = contracts[0] if len(contracts) == 1 else None

    follow_ups = _follow_ups([record, *records_of(root, tree).values()])
    if not errors:
        lines += _follow_up_lines(follow_ups)
    missing, missing_lines = _missing_checks(root, None)
    lines += missing_lines
    lines += [f"FAILED: {error}" for error in errors]
    if errors:
        lines.append("NOT FINISHED: resolve this, then run `finish` again.")
        lines.append(f"Note: {GATE_HINT}.")
    elif blocked:
        lines.append(
            f"OK: finished, except for the blocked criteria: {', '.join(blocked)}"
        )
    else:
        lines.append("OK: finished.")
    data = {
        "ok": not errors,
        "index_tree": tree,
        "head": head,
        "recorded": {label: record["index_tree"]},
        "files": sorted(files),
        "changed_since_record": changed,
        "reviews": reviews,
        "contract": contract_data,
        "contracts": contracts,
        "blocked": blocked,
        "follow_ups": follow_ups,
        "skipped": _skipped(*({"reviews": found} for found in reviews.values())),
        **missing,
        "errors": errors,
        "warnings": warnings,
    }
    return Result(1 if errors else 0, data, lines, warnings)


def cmd_check_commit(root: Path, labels: list[str], rev: str) -> Result:
    if not rev or rev.startswith("-"):
        raise GuardError(f"invalid revision {rev!r}")
    proc = _git(root, "rev-parse", "--verify", "-q", f"{rev}^{{commit}}")
    if proc.returncode != 0:
        raise GuardError(f"cannot resolve commit {rev!r}")
    commit = proc.stdout.strip()
    tree = _out(root, "rev-parse", "--verify", "-q", f"{commit}^{{tree}}")
    parent = first_parent(root, commit) or ""
    differing, errors = [], []
    lines = [f"Commit {commit} has tree {tree}."]
    records = [load_record(root, label) for label in labels]
    for label, record in zip(labels, records):
        if record["index_tree"] != tree:
            differing.append(f"{label!r} recorded {record['index_tree']}")
        elif "parent" not in record:
            errors.append(
                f"`verify {label}` did not pass before this commit; stop push"
            )
        elif record["parent"] != parent:
            errors.append(
                f"the commit's parent is {_short(parent)}, not the "
                f"{_short(record['parent'])} that `verify {label}` checked (amended, "
                "or committed elsewhere); stop push"
            )
        else:
            lines.append(f"Matches the {label!r} record.")
    if differing:
        errors.insert(0, f"{BREACH} ({'; '.join(differing)})")
    else:
        _remember_skipped(root, commit, records)
    if not errors:
        with locked(root):
            _note_checked(root, commit, solved=_joined(*map(_solved, records)))
    follow_ups = _follow_ups([*records, *records_of(root, tree).values()])
    if not _unfinished(root, set().union(*map(_task_of, records))):
        lines += _follow_up_lines(follow_ups)
    missing, missing_lines = _missing_checks(root, commit)
    lines += missing_lines
    lines += [f"FAILED: {error}" for error in errors]
    if not errors:
        lines.append("OK: the commit is the recorded snapshot.")
    data = {"ok": not errors, "commit": commit, "tree": tree, "errors": errors}
    data |= {"follow_ups": follow_ups, "skipped": _skipped(*records), **missing}
    return Result(1 if errors else 0, data, lines)


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--repo",
        default=argparse.SUPPRESS,
        help="Directory inside the Git worktree (default: current directory)",
    )
    common.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit JSON",
    )
    parser = argparse.ArgumentParser(
        description="Check that committed or finished work is what was reviewed.",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="command", required=True)
    record = sub.add_parser(
        "record", parents=[common], help="Record the tree id of the work"
    )
    record.add_argument(
        "label", nargs="?", default="reviewed", help="'reviewed' (default) or 'qa'"
    )
    which = record.add_mutually_exclusive_group()
    which.add_argument(
        "--worktree",
        action="store_true",
        help="Record the files as they are instead of the staged snapshot, for work "
        "that stays uncommitted",
    )
    which.add_argument(
        "--amend",
        action="store_true",
        help="For a user-authorized `git commit --amend`: the review also covers the "
        "commit that it replaces",
    )
    tree = sub.add_parser(
        "tree",
        parents=[common],
        help="Print the tree id of the files as they are and compare it with the "
        "record; changes nothing",
    )
    tree.add_argument("label", nargs="?", default="reviewed")
    review = sub.add_parser(
        "review", parents=[common], help="Store the reviewer's verdict on that tree"
    )
    review.add_argument("label", nargs="?", default="reviewed")
    review.add_argument("--tree", required=True, help="Tree id the reviewer reported")
    review.add_argument("--reviewer", required=True, help="Not the implementer")
    review.add_argument(
        "--verdict",
        required=True,
        choices=VERDICTS,
        help="'skipped' only when the user said so, with their words as the summary",
    )
    review.add_argument("--summary", required=True, help="One line: scope and findings")
    review.add_argument(
        "--follow-up",
        action="append",
        metavar="TEXT",
        help="A finding that does not block; repeatable",
    )
    verify = sub.add_parser(
        "verify", parents=[common], help="Check immediately before `git commit`"
    )
    verify.add_argument("labels", nargs="*", default=["reviewed"], metavar="label")
    choice = verify.add_mutually_exclusive_group(required=True)
    choice.add_argument(
        "--contract",
        metavar="SLUG",
        action="append",
        help="Repeat it when the commit finishes several contracts",
    )
    choice.add_argument(
        "--no-contract",
        metavar="REASON",
        help="Only for commits without code; staged code is refused (AGENTS.md, "
        "CLAUDE.md and Markdown in skills count as code)",
    )
    verify.add_argument(
        "--hooks-checked",
        metavar="REASON",
        help="Allow enabled commit-time hooks after inspecting them",
    )
    verify.add_argument(
        "--contract-exception",
        metavar="REASON",
        help="User-authorized exception: a named contract that is not done only warns. "
        "With several contracts, the reason says for which ones: '<slug>: <reason>'",
    )
    verify.add_argument(
        "--review-exception",
        metavar="REASON",
        help="User-authorized exception: unresolved review findings only warn",
    )
    verify.add_argument(
        "--amend",
        metavar="REASON",
        help="User-authorized `git commit --amend` that replaces HEAD",
    )
    finish = sub.add_parser(
        "finish", parents=[common], help="Final check of work that stays uncommitted"
    )
    finish.add_argument(
        "label",
        nargs="?",
        default="reviewed",
        help="Made with `record LABEL --worktree`",
    )
    choice = finish.add_mutually_exclusive_group()
    choice.add_argument(
        "--contract",
        metavar="SLUG",
        help="Default: every contract that is new or changed since HEAD",
    )
    choice.add_argument(
        "--no-contract",
        metavar="REASON",
        help="Only for work without code; changed code is refused",
    )
    check = sub.add_parser(
        "check-commit", parents=[common], help="Compare a new commit with the record"
    )
    check.add_argument("labels", nargs="*", default=["reviewed"], metavar="label")
    check.add_argument("--rev", default="HEAD")
    return parser


def run(args: argparse.Namespace) -> Result:
    root = repo_root(getattr(args, "repo", None))
    if args.command == "record":
        return cmd_record(root, args.label, args.worktree, args.amend)
    if args.command == "tree":
        return cmd_tree(root, args.label)
    if args.command == "review":
        with locked(root):
            return cmd_review(
                root,
                args.label,
                args.tree,
                args.reviewer,
                args.verdict,
                args.summary,
                args.follow_up or (),
            )
    if args.command == "verify":
        with locked(root):
            return cmd_verify(
                root,
                args.labels,
                args.contract or [],
                args.no_contract,
                args.hooks_checked,
                args.contract_exception,
                args.review_exception,
                args.amend,
            )
    if args.command == "finish":
        return cmd_finish(root, args.label, args.contract, args.no_contract)
    return cmd_check_commit(root, args.labels, args.rev)


_NEXT_MODULE: dict[str, Any] | None = None


def next_step(root: Path) -> str:
    """What next_step.py says about the task that it led last, else how to ask it."""
    global _NEXT_MODULE
    if not _git_path(root, LAST_TASK).is_file():
        return NEXT_STEP
    try:
        if _NEXT_MODULE is None:
            _NEXT_MODULE = runpy.run_path(str(NEXT_SCRIPT))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = _NEXT_MODULE["main"](["--repo", str(root), "--continue"])
    except (Exception, SystemExit):
        return NEXT_STEP
    said = out.getvalue().strip()
    return f"\n{said}" if said and code == 0 else NEXT_STEP


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    json_output = getattr(args, "json_output", False)
    try:
        with _stable_reads():
            result = run(args)
    except (GuardError, OSError) as exc:
        if json_output:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        print(f"commit_guard.py: error: {exc}", file=sys.stderr)
        return 1
    if json_output:
        print(json.dumps(result.data, indent=2))
    else:
        print("\n".join(result.lines))
        for warning in result.warnings:
            print(f"warning: {warning}", file=sys.stderr)
        # After verify and finish the next step is in their own last line, and a
        # reviewer who asks for the tree does not lead the task.
        if result.code or args.command not in ("verify", "finish", "tree"):
            print(next_step(repo_root(getattr(args, "repo", None))))
    return result.code


if __name__ == "__main__":
    # Leave normally when a timeout ends this: that stops git and removes its copies.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(128 + signal.SIGTERM))
    sys.exit(main())
