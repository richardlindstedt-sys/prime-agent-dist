#!/usr/bin/env python3
"""Keep a push from starting hosted CI on GitHub that nobody asked for.

Hosted CI runs only when the user wants it in the repository. Before the first push that
would start workflows on GitHub, the user is asked once, and ENVIRONMENT.md keeps the
answer: `Wanted: hosted CI` lets them run, `Not wanted: hosted CI` switches them off on
GitHub, as `gh workflow disable` does. Switched off, they are off for everyone who uses
the repository, so in a repository that belongs to others nothing is switched off and the
runs of a push are cancelled instead. A result that the user asked for and that only a
workflow gives, such as a release, lets that one run (`--keep`). Commit messages stay as
they are: a `[skip ci]` would also skip the workflows of a later tag.

    hosted_ci.py check [--remote NAME]
        Before the push; changes nothing. Exit 0: the push may go, because the remote is
        not on GitHub, no workflow starts on a push, hosted CI is wanted, or it is not
        wanted and gh can switch the workflows off. Exit 1: ask the user first, because
        ENVIRONMENT.md has no answer yet or nothing here can stop the runs.
    hosted_ci.py off [--keep WORKFLOW ...] [--remote NAME]
        Before the push, after `Not wanted: hosted CI`. Switches off on GitHub each
        active workflow that the push would start, except those to keep, which it
        switches on when they are off; they stay on until an `off` without them. It names
        a workflow that GitHub does not know yet, or that gh may not switch off: `stop`
        cancels its runs. Exit 0: the push may go. Exit 1: ask the user, as after
        `check`, or a workflow to keep could not be switched on.
    hosted_ci.py stop [COMMIT ...] [--keep WORKFLOW ...] [--wait SECONDS] [--remote NAME]
        Right after the push (default HEAD, 45 s). Cancels each run of these commits
        that a push or pull request started, that has not ended and that was created
        at most 120 s before `stop` started; it names older runs and leaves them
        alone, like runs of the workflows to keep (`.github/workflows/<file>`). After
        `Not wanted: hosted CI` it also switches off the workflow of each run that it
        cancelled: one that GitHub did not know before the push, or that `off` could
        not switch off. Exit 0: all of them were cancelled, or none started. Exit 1: one
        could not be cancelled; tell the user which.
    hosted_ci.py wait [COMMIT] [--timeout SECONDS] [--remote NAME]
        After the push, when hosted CI is wanted: its run replaces the local full check.
        Waits until the runs that a push or pull request started for the commit (default
        HEAD) have ended, and names each with its result. Exit 0: all of them passed and
        at least one succeeded, not only skipped. Exit 1: one failed or was cancelled,
        all were skipped, or none started or ended in time (default 3600 s).

Exit 2: it could not run. The remote is the one that `git push` without arguments
uses; an SSH host name counts after ~/.ssh/config (`ssh -G` connects nowhere). The
"Not wanted:" lines are read by repo_scan.py, as for every check that the user declined.
Stdlib only; the only subprocesses are `git`, `gh` and `ssh -G`.
"""

from __future__ import annotations

import argparse
import json
import re
import runpy
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

WORKFLOWS = PurePosixPath(".github/workflows")
SCAN_SCRIPT = (
    Path(__file__).resolve().parent.parent / "agentic-code-qa" / "repo_scan.py"
)
WANTED, NOT_WANTED = "Wanted: hosted CI", "Not wanted: hosted CI"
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
WAIT_SECONDS = 3600
PASSED = {"success", "skipped", "neutral"}  # the conclusions of a run that passed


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


def answer(root: Path) -> str:
    """The user's answer that ENVIRONMENT.md keeps: WANTED, NOT_WANTED or "" when there
    is none. A wish for hosted CI comes first."""
    scan = runpy.run_path(str(SCAN_SCRIPT))
    if WANTED_RE.search(scan["_environment_text"](root)):
        return WANTED
    return NOT_WANTED if scan["is_declined"](root, "hosted CI") else ""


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


def _site(root: Path, remote: str) -> tuple[str, str] | None:
    """The host and OWNER/REPO on GitHub that a push to this remote goes to, or None. A
    remote can have several addresses, and a push goes to all of them."""
    urls = _git(root, "remote", "get-url", "--push", "--all", "--", remote)
    return next(filter(None, map(github, urls.splitlines())), None)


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


def target(root: Path, name: str | None) -> tuple[str, str, str] | str:
    """The host and OWNER/REPO whose workflows a push here starts, with the answer of
    the user (see `answer`), or why there are none to stop."""
    remote = _remote(root, name)
    site = _site(root, remote)
    if site is None:
        return f"{remote} is not on GitHub"
    if not workflows(root):
        return f"no workflow in {WORKFLOWS} starts on a push or pull request"
    said = answer(root)
    if said == WANTED:
        return "hosted CI is wanted here (ENVIRONMENT.md)"
    return (*site, said)


def _asks(host: str, files: list[str], said: str, command: str) -> bool:
    """Whether the user has to be asked before this push; it prints why."""
    why, names = _no_gh(host), ", ".join(files)
    if not said:
        lines = [
            f"ask the user once before this push: it starts {names} on GitHub, and "
            "ENVIRONMENT.md does not say whether hosted CI is wanted here",
            "switch them off on GitHub (the default; they are then off for everyone "
            "who uses the repository) or let them run? Write the answer into "
            f"ENVIRONMENT.md: `{NOT_WANTED}` or `{WANTED}`",
            "in a repository that belongs to others, switch nothing off and write "
            f"nothing: ask whether they may run; after a no, push without `{command}`, "
            "and `hosted_ci.py stop` after the push cancels their runs",
        ]
    elif why:
        lines = [f"ask the user before this push: it starts {names} on GitHub"]
    else:
        return False
    if why:
        lines.append(f"{why}, so nothing can switch them off or cancel their runs")
    print("\n".join(lines))
    return True


def check(root: Path, name: str | None) -> int:
    found = target(root, name)
    if isinstance(found, str):
        print(f"{found}, so no hosted run has to be stopped")
        return 0
    host, _, said = found
    files = workflows(root)
    if _asks(host, files, said, "hosted_ci.py check"):
        return 1
    print(
        f"hosted CI is not wanted here: `hosted_ci.py off` switches {', '.join(files)} "
        "off on GitHub before the push, and `hosted_ci.py stop` cancels what starts "
        "after it"
    )
    return 0


def _switch(host: str, repo: str, workflow: int, how: str) -> str:
    """Switch a workflow on GitHub "enable" or "disable"; why that failed, or ""."""
    path = f"repos/{repo}/actions/workflows/{workflow}/{how}"
    done = _api(host, "-X", "PUT", path)
    return (done.stderr.strip() or f"gh api {path} failed") if done.returncode else ""


def _known(host: str, repo: str) -> dict[str, dict[str, Any]] | str:
    """The workflows that GitHub knows by path, or why it could not tell."""
    path = f"repos/{repo}/actions/workflows?per_page=100"
    done = _api(host, path)
    if done.returncode:
        return done.stderr.strip() or f"gh api {path} failed"
    try:
        found = json.loads(done.stdout)["workflows"]
        return {w["path"]: w for w in found if w.get("state") != "deleted"}
    except (ValueError, KeyError, TypeError) as exc:
        return f"gh api {path}: unexpected answer ({exc})"


def off(root: Path, name: str | None, keep: list[str]) -> int:
    found = target(root, name)
    if isinstance(found, str):
        print(f"{found}, so nothing has to be switched off")
        return 0
    host, repo, said = found
    files, kept = workflows(root), _kept(root, keep)
    if _asks(host, files, said, "hosted_ci.py off"):
        return 1
    known = _known(host, repo)
    if isinstance(known, str):
        print(
            f"could not read the workflows on GitHub ({known}), so `hosted_ci.py stop` "
            "cancels the runs of this push instead: tell the user"
        )
        return 0
    failed = 0
    for path in files:
        workflow = known.get(path)
        if workflow is None:
            then = "it runs, as asked"
            if path not in kept:
                then = "`hosted_ci.py stop` cancels its first run and switches it off"
            print(f"new to GitHub: {path}; {then}")
        elif path in kept and workflow.get("state") == "active":
            print(f"kept {path}")
        elif path in kept:
            if why := _switch(host, repo, workflow["id"], "enable"):
                print(f"could not switch on {path}, which this task needs: {why}")
                failed += 1
            else:
                print(f"switched on {path}, which this task needs")
        elif workflow.get("state") == "active":
            if why := _switch(host, repo, workflow["id"], "disable"):
                print(
                    f"could not switch off {path}: {why}. `hosted_ci.py stop` cancels "
                    "its runs after the push instead: tell the user"
                )
            else:
                print(f"switched off {path}")
    return 1 if failed else 0


def _open_runs(host: str, repo: str, sha: str) -> list[tuple[float, dict[str, Any]]]:
    """The runs of a commit that have not ended, with the time they were created."""
    return [
        item for item in _runs(host, repo, sha) if item[1].get("status") != "completed"
    ]


def _runs(host: str, repo: str, sha: str) -> list[tuple[float, dict[str, Any]]]:
    """The runs of a commit, with the time they were created."""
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
    found = target(root, name)
    if isinstance(found, str):
        print(f"{found}, so no hosted run has to be stopped")
        return 0
    host, repo, said = found
    kept = _kept(root, keep)
    if why := _no_gh(host):
        raise Failure(f"{why}, so the runs of this push cannot be cancelled")
    shas = [
        _git(root, "rev-parse", "--verify", f"{commit}^{{commit}}")
        for commit in commits
    ]
    since, deadline = started - BEFORE_SECONDS, time.monotonic() + wait
    seen: set[int] = set()
    switched: set[int] = set()  # workflows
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
                    continue
                failed += not _cancel(host, repo, run, about)
                workflow = run.get("workflow_id")
                if said != NOT_WANTED or workflow is None or workflow in switched:
                    continue
                switched.add(workflow)
                _switch_off(host, repo, run)
        now = time.monotonic()
        if now >= deadline or (new and now - last >= QUIET_SECONDS):
            break
        time.sleep(min(POLL_SECONDS, deadline - now))
    if not new:
        print("no hosted run started")
    return 1 if failed else 0


def wait(root: Path, name: str | None, commit: str, timeout: float) -> int:
    remote = _remote(root, name)
    site = _site(root, remote)
    if site is None:
        raise Failure(f"{remote} is not on GitHub, so no hosted run can prove {commit}")
    host, repo = site
    if why := _no_gh(host):
        raise Failure(f"{why}, so the hosted runs cannot be seen")
    sha = _git(root, "rev-parse", "--verify", f"{commit}^{{commit}}")
    deadline = time.monotonic() + timeout
    seen, last = 0, time.monotonic()
    while True:
        runs = [
            run for _, run in _runs(host, repo, sha) if run.get("event") in PUSH_EVENTS
        ]
        now = time.monotonic()
        if len(runs) != seen:  # one that starts later still counts
            seen, last = len(runs), now
        ended = all(run.get("status") == "completed" for run in runs)
        if runs and ended and now - last >= QUIET_SECONDS:
            break
        if now >= deadline:
            what = "ended" if runs else "started"
            print(f"no hosted run of {sha[:12]} {what} within {timeout:g} s")
            return 1
        time.sleep(min(POLL_SECONDS, deadline - now))
    failed = 0
    for run in runs:
        result = run.get("conclusion") or "unknown"
        failed += result not in PASSED
        about = f"run {run['id']}: {run.get('name')} ({run.get('event')})"
        print(f"{result}: {about} {run.get('html_url', '')}".rstrip())
    if not any(run.get("conclusion") == "success" for run in runs):
        print("no hosted run of this commit succeeded, so none checked it")
        failed += 1
    return 1 if failed else 0


def _switch_off(host: str, repo: str, run: dict[str, Any]) -> None:
    """The workflow of a run that was cancelled: GitHub did not know it before the
    push, or `off` could not switch it off."""
    if why := _switch(host, repo, run["workflow_id"], "disable"):
        print(
            f"could not switch off {run.get('path')}: {why}. Later pushes start it "
            "again: tell the user"
        )
    else:
        print(f"switched off {run.get('path')}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    first = commands.add_parser("check", help="before a push: may it go?")
    first.add_argument("--remote", help="the remote of the push")
    switch = commands.add_parser(
        "off", help="before a push: switch off the workflows that nobody wants"
    )
    switch.add_argument(
        "--keep",
        action="append",
        default=[],
        metavar="WORKFLOW",
        help="a workflow that runs, as .github/workflows/<file>",
    )
    switch.add_argument("--remote", help="the remote of the push")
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
    result = commands.add_parser(
        "wait", help="after a push: wait for its hosted runs and their result"
    )
    result.add_argument("commit", nargs="?", default="HEAD", metavar="COMMIT")
    result.add_argument(
        "--timeout", type=float, default=WAIT_SECONDS, metavar="SECONDS"
    )
    result.add_argument("--remote", help="the remote of the push")
    return parser


def main(argv: list[str] | None = None) -> int:
    started = time.time()
    args = _parser().parse_args(argv)
    try:
        root = Path(_git(Path.cwd(), "rev-parse", "--show-toplevel"))
        if args.command == "check":
            return check(root, args.remote)
        if args.command == "off":
            return off(root, args.remote, args.keep)
        if args.command == "wait":
            return wait(root, args.remote, args.commit, args.timeout)
        return stop(root, args.remote, args.commits, args.wait, started, args.keep)
    except (Failure, OSError) as exc:
        print(f"hosted_ci.py: error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
