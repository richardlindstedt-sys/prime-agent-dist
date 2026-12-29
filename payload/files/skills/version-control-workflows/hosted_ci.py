#!/usr/bin/env python3
"""Keep a push from starting hosted CI on GitHub that nobody asked for.

Hosted CI runs only when the user asked for it in the repository, which a line
`Wanted: hosted CI` in ENVIRONMENT.md keeps, or when a requested result such as a
release needs a workflow; then only that workflow runs (`stop --keep`). Otherwise the
runs that a push starts are cancelled at once. Commit messages stay as they are: a
`[skip ci]` would also skip the workflows of a later tag.

    hosted_ci.py check [--remote NAME]
        Before the push. Exit 0: the push may go, because the remote is not on GitHub,
        every workflow starts only on events that no push causes, hosted CI is wanted,
        or gh can cancel the runs (it names the workflows). Exit 1: the push would
        start workflows that nothing can cancel, so ask the user first.
    hosted_ci.py stop [COMMIT ...] [--keep WORKFLOW ...] [--wait SECONDS] [--remote NAME]
        Right after the push (default HEAD, 45 s). Cancels each run of these commits
        that a push or pull request started, that has not ended and that was created
        at most 120 s before `stop` started; it names older runs and leaves them
        alone, like runs of the workflows to keep (`.github/workflows/<file>`).
        Exit 0: all of them were cancelled, or none started. Exit 1: one could not be
        cancelled; tell the user which.

Exit 2: it could not run. The remote is the one that `git push` without arguments
uses; an SSH host name counts after ~/.ssh/config (`ssh -G` connects nowhere). Stdlib
only; the only subprocesses are `git`, `gh` and `ssh -G`.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

WORKFLOWS = PurePosixPath(".github/workflows")
WANTED_RE = re.compile(
    r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?wanted:\s*hosted ci\s*$", re.I | re.M
)
ON_RE = re.compile(r"""^(["']?)on\1\s*:(.*)$""")
NAME_RE = re.compile(r"""^\s*(?:-\s+)?(["']?)([\w-]+)\1\s*(?::|$)""")
COMMENT_RE = re.compile(r"(?:^|\s)#.*")
# Events that no push and no pull request causes. A workflow with any other event counts.
NO_PUSH = frozenset(
    (
        "branch_protection_rule discussion discussion_comment fork gollum issue_comment "
        "issues label milestone project project_card project_column public "
        "pull_request_review pull_request_review_comment registry_package release "
        "repository_dispatch schedule watch workflow_call workflow_dispatch"
    ).split()
)
# The events of runs that a push or a pull request starts.
PUSH_EVENTS = frozenset(
    "push pull_request pull_request_target create workflow_run merge_group".split()
)
URL_RE = re.compile(
    r"^([a-z][a-z0-9+.-]*)://(?:[^@/]*@)?([^/:?#]+)(?::\d*)?/(.+)$", re.I
)
SCP_RE = re.compile(r"^(?:[^@/:]+@)?([^/:]+):(?!//)(.+)$")  # [user@]host:path
HOST_NAMES = {"ssh.github.com": "github.com", "www.github.com": "github.com"}
POLL_SECONDS = 3
QUIET_SECONDS = 10  # after the last new run
BEFORE_SECONDS = 120  # runs created this long before `stop` started are new


class Failure(Exception):
    pass


def workflows(root: Path) -> list[str]:
    """The workflow files that a push or a pull request can start; one that cannot be
    read, or whose `on:` this reading does not understand, counts."""
    folder = root / WORKFLOWS
    found = []
    for path in sorted(folder.iterdir()) if folder.is_dir() else []:
        if path.suffix not in (".yml", ".yaml") or not path.is_file():
            continue
        try:
            events = _events(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            events = None
        if events is None or not NO_PUSH.issuperset(events):
            found.append((WORKFLOWS / path.name).as_posix())
    return found


def _events(text: str) -> list[str] | None:
    """The event names of the top-level `on:` key, or None when it is missing or not
    a plain name, list or mapping (an anchor, for example)."""
    lines = [COMMENT_RE.sub("", line).rstrip() for line in text.splitlines()]
    for index, line in enumerate(lines):
        if match := ON_RE.match(line):
            if value := match[2].strip():
                return _inline(value)
            return _block(lines[index + 1 :])
    return None


def _inline(value: str) -> list[str] | None:
    """The names of `on: name` or `on: [name, ...]`."""
    inner = value[1:-1] if value.startswith("[") and value.endswith("]") else value
    names = [part.strip().strip("\"'") for part in inner.split(",")]
    return names if all(re.fullmatch(r"[\w-]+", name) for name in names) else None


def _block(lines: list[str]) -> list[str] | None:
    """The names at the first level of the block that follows a key."""
    block = []
    for line in lines:
        if line and not line[0].isspace() and not line.startswith("-"):
            break  # the next top-level key
        if line.strip():
            block.append(line)
    if not block:
        return None
    depth = min(len(line) - len(line.lstrip()) for line in block)
    names = []
    for line in block:
        if len(line) - len(line.lstrip()) == depth:
            if not (match := NAME_RE.match(line)):
                return None
            names.append(match[2])
    return names


def wanted(root: Path) -> bool:
    """Whether ENVIRONMENT.md keeps the user's wish for hosted CI."""
    try:
        text = (root / "ENVIRONMENT.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return WANTED_RE.search(text) is not None


def github(url: str) -> tuple[str, str] | None:
    """The host and OWNER/REPO of a remote URL on GitHub, or None."""
    if match := URL_RE.match(url.strip()):
        scheme, host, path = match.groups()
        if "ssh" in scheme.lower():
            host = _ssh_host(host)
    elif match := SCP_RE.match(url.strip()):
        host, path = _ssh_host(match[1]), match[2]
    else:
        return None
    host = HOST_NAMES.get(host.lower(), host.lower())
    path = path.strip("/").removesuffix(".git")
    if host != "github.com" and not host.endswith(".ghe.com") or path.count("/") != 1:
        return None
    return host, path


def _ssh_host(name: str) -> str:
    """The host that ssh connects to for `name` after its configuration, which maps
    an alias such as github-work to github.com; `name` itself without ssh."""
    if name.startswith("-") or shutil.which("ssh") is None:
        return name
    found = re.search(r"^hostname (\S+)$", _run("ssh", "-G", name).stdout, re.M)
    return found[1] if found else name


def _run(*command: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - only git, gh and ssh -G, no shell
        command,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )


def _git(root: Path, *args: str) -> str:
    done = _run("git", "-C", str(root), *args)
    if done.returncode:
        raise Failure(f"git {' '.join(args)}: {done.stderr.strip()}")
    return done.stdout.strip()


def _remote(root: Path, name: str | None) -> str:
    """The remote that `git push` without arguments uses, unless one is named."""
    if name:
        return name
    head = _run("git", "-C", str(root), "symbolic-ref", "--short", "-q", "HEAD")
    keys = ["remote.pushDefault"]
    if branch := head.stdout.strip():
        keys = [f"branch.{branch}.pushRemote", *keys, f"branch.{branch}.remote"]
    for key in keys:
        if found := _run("git", "-C", str(root), "config", "--get", key).stdout.strip():
            return found
    return "origin"


def _api(host: str, *args: str) -> subprocess.CompletedProcess[str]:
    """`gh api` on this host, also when GH_HOST names another one."""
    return _run("gh", "api", "--hostname", host, *args)


def _no_gh(host: str) -> str:
    """Why gh cannot cancel runs on this host, or ""."""
    if shutil.which("gh") is None:
        return "gh is not installed"
    if _run("gh", "auth", "status", "--hostname", host).returncode:
        return f"gh is not logged in for {host}"
    return ""


def _target(root: Path, name: str | None) -> tuple[str, str] | str:
    """The host and OWNER/REPO whose runs a push here starts, or why there are none to
    stop."""
    remote = _remote(root, name)
    site = github(_git(root, "remote", "get-url", "--push", "--", remote))
    if site is None:
        return f"{remote} is not on GitHub"
    if not workflows(root):
        return f"no workflow in {WORKFLOWS} starts on a push or pull request"
    if wanted(root):
        return "hosted CI is wanted here (ENVIRONMENT.md)"
    return site


def check(root: Path, name: str | None) -> int:
    target = _target(root, name)
    if isinstance(target, str):
        print(f"{target}, so no hosted run has to be stopped")
        return 0
    files = ", ".join(workflows(root))
    if why := _no_gh(target[0]):
        print(f"ask the user before this push: it starts {files} on GitHub")
        print(f"{why}, so nothing can cancel these runs")
        return 1
    print(
        f"the push can start {files} on GitHub; `hosted_ci.py stop` cancels those runs"
    )
    return 0


def _open_runs(host: str, repo: str, sha: str) -> list[tuple[float, dict[str, Any]]]:
    """The runs of a commit that have not ended, with the time they were created."""
    path = f"repos/{repo}/actions/runs?head_sha={sha}&per_page=100"
    done = _api(host, path)
    if done.returncode:
        raise Failure(f"gh api {path}: {done.stderr.strip()}")
    try:
        runs = json.loads(done.stdout)["workflow_runs"]
        return [
            (
                datetime.fromisoformat(
                    run["created_at"].replace("Z", "+00:00")
                ).timestamp(),
                run,
            )
            for run in runs
            if run.get("status") != "completed"
        ]
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise Failure(f"gh api {path}: unexpected answer ({exc})") from exc


def _cancel(host: str, repo: str, run: dict[str, Any], about: str) -> bool:
    done = _api(host, "-X", "POST", f"repos/{repo}/actions/runs/{run['id']}/cancel")
    if done.returncode:
        print(f"could not cancel {about}: {done.stderr.strip()}")
        return False
    print(f"cancelled {about}")
    return True


def _kept(root: Path, keep: list[str]) -> set[str]:
    """The workflow files to keep, as the runs name them. A wrong name would cancel the
    run that was asked for."""
    kept = {str(PurePosixPath(path)) for path in keep}
    for path in kept:
        if PurePosixPath(path).parent != WORKFLOWS or not (root / path).is_file():
            raise Failure(f"--keep {path}: no workflow file in {WORKFLOWS}")
    return kept


def stop(
    root: Path,
    name: str | None,
    commits: list[str],
    wait: float,
    started: float,
    keep: list[str],
) -> int:
    target = _target(root, name)
    if isinstance(target, str):
        print(f"{target}, so no hosted run has to be stopped")
        return 0
    host, repo = target
    kept = _kept(root, keep)
    if why := _no_gh(host):
        raise Failure(f"{why}, so the runs of this push cannot be cancelled")
    shas = [
        _git(root, "rev-parse", "--verify", f"{commit}^{{commit}}")
        for commit in commits
    ]
    since, deadline = started - BEFORE_SECONDS, time.monotonic() + wait
    seen: set[int] = set()
    new, failed, last = 0, 0, 0.0
    while True:
        for sha in dict.fromkeys(shas):
            for created, run in _open_runs(host, repo, sha):
                if run["id"] in seen or run.get("event") not in PUSH_EVENTS:
                    continue  # a run that someone started by hand, for example
                seen.add(run["id"])
                about = f"run {run['id']}: {run.get('name')} ({run.get('event')})"
                if created < since:
                    print(f"left {about}, created {run['created_at']} before this push")
                    continue
                new, last = new + 1, time.monotonic()
                if run.get("path") in kept:
                    print(f"kept {about}")
                else:
                    failed += not _cancel(host, repo, run, about)
        now = time.monotonic()
        if now >= deadline or (new and now - last >= QUIET_SECONDS):
            break
        time.sleep(min(POLL_SECONDS, deadline - now))
    if not new:
        print("no hosted run started")
    return 1 if failed else 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    first = commands.add_parser("check", help="before a push: may it go?")
    first.add_argument("--remote", help="the remote of the push")
    after = commands.add_parser("stop", help="after a push: cancel the runs it started")
    after.add_argument("commits", nargs="*", default=["HEAD"], metavar="COMMIT")
    after.add_argument(
        "--keep",
        action="append",
        default=[],
        metavar="WORKFLOW",
        help="a workflow whose runs go on, as .github/workflows/<file>",
    )
    after.add_argument("--wait", type=float, default=45, metavar="SECONDS")
    after.add_argument("--remote", help="the remote of the push")
    return parser


def main(argv: list[str] | None = None) -> int:
    started = time.time()
    args = _parser().parse_args(argv)
    try:
        root = Path(_git(Path.cwd(), "rev-parse", "--show-toplevel"))
        if args.command == "check":
            return check(root, args.remote)
        return stop(root, args.remote, args.commits, args.wait, started, args.keep)
    except (Failure, OSError) as exc:
        print(f"hosted_ci.py: error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
