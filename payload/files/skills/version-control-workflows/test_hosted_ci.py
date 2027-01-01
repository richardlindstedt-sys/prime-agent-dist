#!/usr/bin/env python3
"""Tests for hosted_ci.py, with a stand-in for gh and temporary Git repositories."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent / "hosted_ci.py"
GIT_REDIRECTS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
GITHUB = "https://github.com/owner/project.git"
CI = "name: CI\non:\n  push:\n    branches: [main]\n  workflow_dispatch:\n"
NOT_WANTED = "# Environment\n\n- Not wanted: hosted CI (it costs money)\n"
# Answers like `gh api` from STATE: the workflows that GitHub knows, and runs by
# head_sha, each visible from its "from_call"-th listing on and completed as "ends_as"
# from its "ends_at_call"-th; a cancelled run is completed afterwards. What "deny" names fails as without the right to do it.
GH = """#!PYTHON
import json, sys
from pathlib import Path

state_path = Path("STATE")
args = sys.argv[1:]
with open(state_path.with_name("gh-calls.jsonl"), "a") as log:
    log.write(json.dumps(args) + "\\n")
state = json.loads(state_path.read_text())
if args[:2] == ["auth", "status"]:
    sys.exit(0 if state["logged_in"] else 1)
path = args[-1]
base = "repos/" + state["repo"] + "/actions/"
if not path.startswith(base):
    sys.exit("gh: Not Found (HTTP 404)")
denied = "gh: Must have admin rights to Repository. (HTTP 403)"
if path.startswith(base + "workflows/"):
    workflow_id, how = path.split("/")[-2:]
    if "PUT" not in args or how not in ("enable", "disable"):
        sys.exit("gh: Not Found (HTTP 404)")
    if how in state["deny"]:
        sys.exit(denied)
    found = [w for w in state["workflows"] if w["id"] == int(workflow_id)]
    if not found:
        sys.exit("gh: Not Found (HTTP 404)")
    found[0]["state"] = "active" if how == "enable" else "disabled_manually"
elif path.startswith(base + "workflows?"):
    if "list" in state["deny"]:
        sys.exit(denied)
    flows = state["workflows"]
    print(json.dumps({"total_count": len(flows), "workflows": flows}))
elif "POST" in args:
    run_id = int(path.split("/")[-2])
    if run_id in state["fail_cancel"]:
        sys.exit("gh: Cannot cancel a workflow run that is completed. (HTTP 409)")
    state["cancelled"].append(run_id)
    print("{}")
else:
    state["listings"] += 1
    sha = path.split("head_sha=")[1].split("&")[0]
    runs = []
    for run in state["runs"].get(sha, []):
        if run.get("from_call", 1) <= state["listings"]:
            if run["id"] in state["cancelled"]:
                run = dict(run, status="completed", conclusion="cancelled")
            elif run.get("ends_at_call", 0) and run["ends_at_call"] <= state["listings"]:
                run = dict(run, status="completed", conclusion=run["ends_as"])
            runs.append(run)
    print(json.dumps({"total_count": len(runs), "workflow_runs": runs}))
state_path.write_text(json.dumps(state))
"""


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if done.returncode:
        raise AssertionError(f"git {' '.join(args)}: {done.stderr}")
    return done.stdout.strip()


def ago(seconds: float) -> str:
    when = datetime.fromtimestamp(time.time() - seconds, timezone.utc)
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def run(run_id: int, sha: str, age: float, status: str = "in_progress", **more):
    return {
        "id": run_id,
        "name": f"workflow {run_id}",
        "event": "push",
        "head_sha": sha,
        "status": status,
        "created_at": ago(age),
        "path": ".github/workflows/ci.yml",
        "workflow_id": 7,
        **more,
    }


def flow(workflow_id: int, name: str, state: str = "active") -> dict:
    """A workflow as GitHub knows it."""
    path = name if name.startswith("dynamic/") else f".github/workflows/{name}"
    return {"id": workflow_id, "name": name, "path": path, "state": state}


def load():
    """hosted_ci.py as a module, whose constants a test can change."""
    spec = importlib.util.spec_from_file_location("hosted_ci", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class HostedCiTest(unittest.TestCase):
    def setUp(self):
        env = {k: v for k, v in os.environ.items() if k not in GIT_REDIRECTS}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        git_path = shutil.which("git")
        assert git_path
        (self.bin / "git").symlink_to(git_path)  # and no gh of this computer
        env.update(HOME=str(self.tmp), PATH=str(self.bin))
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Test User")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "remote", "add", "origin", GITHUB)
        self.write(".github/workflows/ci.yml", CI)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "first")
        self.head = git(self.repo, "rev-parse", "HEAD")
        self.state = self.tmp / "gh-state.json"

    def write(self, name: str, text: str) -> None:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def gh(
        self, runs=None, logged_in=True, fail_cancel=(), workflows=(), deny=()
    ) -> None:
        """Put the stand-in for gh on PATH."""
        state = {
            "repo": "owner/project",
            "runs": runs or {},
            "logged_in": logged_in,
            "fail_cancel": list(fail_cancel),
            "cancelled": [],
            "listings": 0,
            "workflows": list(workflows),
            "deny": list(deny),
        }
        self.state.write_text(json.dumps(state))
        stand_in = self.bin / "gh"
        text = GH.replace("PYTHON", sys.executable).replace("STATE", str(self.state))
        stand_in.write_text(text)
        stand_in.chmod(0o755)

    def calls(self) -> list[list[str]]:
        log = self.tmp / "gh-calls.jsonl"
        lines = log.read_text().splitlines() if log.exists() else []
        return [json.loads(line) for line in lines]

    def cancels(self) -> list[str]:
        return [call[-1] for call in self.calls() if "POST" in call]

    def switches(self) -> list[str]:
        """The workflows switched on or off, as `ID/enable` or `ID/disable`."""
        calls = [call[-1] for call in self.calls() if "PUT" in call]
        return ["/".join(path.split("/")[-2:]) for path in calls]

    def states(self) -> dict[str, str]:
        """The state of each workflow on GitHub, by path."""
        state = json.loads(self.state.read_text())
        return {w["path"]: w["state"] for w in state["workflows"]}

    def push(self, sha: str) -> None:
        """What GitHub does at a push: each active workflow that the push starts runs,
        and so does one that GitHub did not know."""
        state = json.loads(self.state.read_text())
        known = {w["path"]: w for w in state["workflows"]}
        for path in load().workflows(self.repo):
            if path not in known:
                known[path] = flow(100 + len(known), path.rsplit("/", 1)[-1])
                state["workflows"].append(known[path])
            if known[path]["state"] == "active":
                runs = state["runs"].setdefault(sha, [])
                more = {"path": path, "workflow_id": known[path]["id"]}
                runs.append(run(500 + len(runs), sha, 1, **more))
        self.state.write_text(json.dumps(state))

    def cli(self, *args: str, cwd: Path | None = None) -> tuple[int, str]:
        done = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args],
            cwd=cwd or self.repo,
            capture_output=True,
            text=True,
            timeout=60,
        )
        return done.returncode, done.stdout + done.stderr

    def test_hosted_ci_workflows_that_a_push_or_pull_request_starts(self):
        folder = ".github/workflows/"
        starts = {
            "inline.yml": "on: push\njobs: {}\n",
            "list.yaml": "name: x\non: [workflow_dispatch, pull_request]  # both\n",
            "mapping.yml": CI,
            "quoted.yml": "'on':\n  pull_request_target:\n    types: [opened]\n",
            "items.yml": "on:\n- workflow_dispatch\n- push\njobs:\n  a: {}\n",
            "unknown.yml": "name: no trigger that this reading finds\n",
            "anchor.yml": "on: &triggers\n  workflow_dispatch:\n",
            "merged.yml": "on:\n  <<: *triggers\n  schedule:\n",
            "deploy.yml": "on: deployment_status\n",
        }
        others = {
            "called.yml": "on:\n  workflow_call:\njobs:\n  push:\n    runs-on: x\n",
            "later.yml": "on: workflow_dispatch  # push: later\n",
            "review.yml": "on:\n  pull_request_review:\n    types: [submitted]\n",
            "nested.yml": "on:\n  schedule:\n    - cron: '0 0 * * *'\n  release:\n"
            "    types: [published]\n    push: no\n",
            "notes.md": "on: push\n",
            "issues.yml": "on: [issues, 'schedule']\n",
        }
        for name, text in {**starts, **others}.items():
            self.write(folder + name, text)
        (self.repo / folder / "binary.yml").write_bytes(b"on: \xff\xfe\n")
        self.write(folder + "deeper/sub.yml", "on: push\n")
        workflows = runpy.run_path(str(SCRIPT))["workflows"]
        expected = sorted([*starts, "binary.yml", "ci.yml"])
        self.assertEqual(workflows(self.repo), [folder + name for name in expected])
        self.assertEqual(workflows(self.tmp), [])

    def test_hosted_ci_the_answer_in_environment_md(self):
        hosted_ci = load()
        answer = hosted_ci.answer
        wanted, declined = hosted_ci.WANTED, hosted_ci.NOT_WANTED
        self.assertEqual(answer(self.repo), "")
        cases = {
            "Wanted: hosted CI": wanted,
            "- wanted: Hosted CI": wanted,
            "* WANTED:  hosted ci ": wanted,
            "1. Wanted: hosted CI": wanted,
            "Not wanted: hosted CI": declined,
            "- not wanted: Hosted CI (it costs money)": declined,
            "Not wanted: browser tests, hosted CI": declined,
            "Not wanted: tests\nWanted: hosted CI": wanted,  # a wish comes first
            "Hosted CI is not wanted": "",
            "Wanted: hosted CI for releases": "",
            "Not wanted: hosted CI for releases": "",
            "Not wanted: CI": "",
        }
        for lines, expected in cases.items():
            self.write("ENVIRONMENT.md", f"# Environment\n\n{lines}\n")
            self.assertEqual(answer(self.repo), expected, lines)
        self.assertIsNone(hosted_ci.WANTED_RE.search("Not wanted: hosted CI"))

    def test_hosted_ci_not_wanted_declines_no_check(self):
        scan = runpy.run_path(
            str(SCRIPT.parent.parent / "agentic-code-qa/repo_scan.py")
        )
        names = [
            *scan["SCANS"],
            *scan["TEXT_CHECKS"],
            *(name for name, _ in scan["INTERFACE_TESTS"].values()),
            scan["UI_CHECK"],
            scan["PUSH_HOOK"],
            "tests",
            "linter for Python",
            "type checker for Python",
            "format for Python",
            "lock file",
            "Git",
            "scripts/check",
        ]
        self.write("ENVIRONMENT.md", NOT_WANTED)
        self.assertTrue(scan["is_declined"](self.repo, "hosted CI"))
        for name in names:
            self.assertFalse(scan["is_declined"](self.repo, name), name)

    def test_hosted_ci_github_remotes(self):
        github = runpy.run_path(str(SCRIPT))["github"]
        site = ("github.com", "owner/project")
        for url in (
            GITHUB,
            "https://github.com/owner/project",
            "git@github.com:owner/project.git",
            "ssh://git@ssh.github.com:443/owner/project.git",
            "https://user:" + "to" + "ken@GitHub.com/owner/project.git/",
        ):
            self.assertEqual(github(url), site, url)
        ghe = "git@tenant.ghe.com:owner/project.git"
        self.assertEqual(github(ghe), ("tenant.ghe.com", "owner/project"))
        for url in (
            "https://gitlab.com/owner/project.git",
            "https://github.example.com/owner/project.git",
            "/srv/git/project.git",
            "file:///srv/git/project.git",
            "../project",
            "https://github.com/owner",
        ):
            self.assertIsNone(github(url), url)

    def test_hosted_ci_without_an_answer_asks_once_before_the_push(self):
        self.gh(workflows=[flow(7, "ci.yml")])
        for command in ("check", "off"):
            code, out = self.cli(command)
            self.assertEqual(code, 1, out)
            lines = out.splitlines()
            self.assertEqual(
                lines[0],
                "ask the user once before this push: it starts .github/workflows/ci.yml "
                "on GitHub, and ENVIRONMENT.md does not say whether hosted CI is wanted "
                "here",
            )
            self.assertIn("switch them off on GitHub (the default; they are", lines[1])
            self.assertIn("off for everyone who uses the repository", lines[1])
            self.assertIn("`Not wanted: hosted CI` or `Wanted: hosted CI`", lines[1])
            self.assertIn(
                "a repository that belongs to others, switch nothing", lines[2]
            )
            self.assertIn(
                f"after a no, push without `hosted_ci.py {command}`", lines[2]
            )
            self.assertEqual(len(lines), 3, out)
        self.assertEqual(self.switches(), [])
        self.assertEqual(self.states(), {".github/workflows/ci.yml": "active"})

    def test_hosted_ci_refuses_a_push_that_gh_cannot_stop(self):
        asks = "ask the user before this push: it starts .github/workflows/ci.yml on GitHub"
        for environment in ("", NOT_WANTED):
            self.write("ENVIRONMENT.md", environment)
            for command in ("check", "off"):
                code, out = self.cli(command)
                self.assertEqual(code, 1, out)
                self.assertIn(asks if environment else "ask the user once", out)
                self.assertIn(
                    "gh is not installed, so nothing can switch them off", out
                )
        self.gh(logged_in=False)
        code, out = self.cli("check")
        self.assertEqual(code, 1, out)
        self.assertIn(asks, out)
        self.assertIn("gh is not logged in for github.com", out)
        self.assertEqual(self.calls(), [["auth", "status", "--hostname", "github.com"]])

    def test_hosted_ci_check_lets_a_push_go_where_it_is_not_wanted(self):
        self.write("ENVIRONMENT.md", NOT_WANTED)
        self.gh()
        code, out = self.cli("check")
        self.assertEqual(code, 0, out)
        self.assertIn(
            "hosted CI is not wanted here: `hosted_ci.py off` switches "
            ".github/workflows/ci.yml off on GitHub before the push",
            out,
        )
        self.assertEqual(self.switches(), [])

    def test_hosted_ci_not_wanted_switches_off_and_the_push_starts_nothing(self):
        folder = ".github/workflows/"
        self.write(folder + "release.yml", "on:\n  push:\n    tags: [v*]\n")
        self.write(folder + "by-hand.yml", "on: workflow_dispatch\n")
        self.write(folder + "new.yml", "on: pull_request\n")
        self.write("ENVIRONMENT.md", NOT_WANTED)
        dependabot = "dynamic/dependabot/dependabot-updates"
        self.gh(
            workflows=[
                flow(7, "ci.yml"),
                flow(8, "release.yml"),
                flow(9, "by-hand.yml"),
                flow(10, "old.yml", "disabled_manually"),
                flow(11, dependabot),
            ]
        )
        code, out = self.cli("off")
        self.assertEqual(code, 0, out)
        self.assertEqual(
            out.splitlines(),
            [
                f"switched off {folder}ci.yml",
                f"new to GitHub: {folder}new.yml; `hosted_ci.py stop` cancels its first "
                "run and switches it off",
                f"switched off {folder}release.yml",
            ],
        )
        self.assertEqual(self.switches(), ["7/disable", "8/disable"])
        # GitHub starts only the workflow that it did not know.
        self.push(self.head)
        code, out = self.cli("stop", "--wait", "0")
        self.assertEqual(code, 0, out)
        self.assertIn("cancelled run 500: workflow 500 (push)", out)
        self.assertIn(f"switched off {folder}new.yml", out)
        self.assertEqual(
            self.cancels(), ["repos/owner/project/actions/runs/500/cancel"]
        )
        self.assertEqual(
            self.states(),
            {
                f"{folder}ci.yml": "disabled_manually",
                f"{folder}release.yml": "disabled_manually",
                f"{folder}by-hand.yml": "active",
                f"{folder}old.yml": "disabled_manually",
                dependabot: "active",
                f"{folder}new.yml": "disabled_manually",
            },
        )
        # The next push starts nothing at all.
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "second")
        head = git(self.repo, "rev-parse", "HEAD")
        code, out = self.cli("off")
        self.assertEqual((code, out), (0, ""))
        self.push(head)
        code, out = self.cli("stop", "--wait", "0")
        self.assertEqual((code, out), (0, "no hosted run started\n"))

    def test_hosted_ci_without_the_right_to_switch_off_cancels(self):
        self.write("ENVIRONMENT.md", NOT_WANTED)
        self.gh(workflows=[flow(7, "ci.yml")], deny=["disable"])
        code, out = self.cli("off")
        self.assertEqual(code, 0, out)
        self.assertEqual(
            out,
            "could not switch off .github/workflows/ci.yml: gh: Must have admin rights "
            "to Repository. (HTTP 403). `hosted_ci.py stop` cancels its runs after the "
            "push instead: tell the user\n",
        )
        self.push(self.head)
        code, out = self.cli("stop", "--wait", "0")
        self.assertEqual(code, 0, out)
        self.assertIn("cancelled run 500", out)
        self.assertIn("could not switch off .github/workflows/ci.yml: gh: Must", out)
        self.assertIn("Later pushes start it again: tell the user", out)
        self.assertEqual(self.states(), {".github/workflows/ci.yml": "active"})
        # Without the right to read the workflows, too.
        self.gh(workflows=[flow(7, "ci.yml")], deny=["list"])
        code, out = self.cli("off")
        self.assertEqual(code, 0, out)
        self.assertTrue(out.startswith("could not read the workflows on GitHub (gh: "))
        self.assertIn("so `hosted_ci.py stop` cancels the runs of this push", out)

    def test_hosted_ci_keeps_the_workflow_that_was_asked_for_where_not_wanted(self):
        release = ".github/workflows/release.yml"
        self.write(release, "on:\n  push:\n    tags: [v*]\n")
        self.write("ENVIRONMENT.md", NOT_WANTED)
        workflows = [flow(7, "ci.yml"), flow(8, "release.yml", "disabled_manually")]
        self.gh(workflows=workflows)
        code, out = self.cli("off", "--keep", release)
        self.assertEqual(code, 0, out)
        self.assertIn(f"switched on {release}, which this task needs", out)
        self.assertIn("switched off .github/workflows/ci.yml", out)
        self.assertEqual(self.cli("off", "--keep", release), (0, f"kept {release}\n"))
        self.push(self.head)
        code, out = self.cli("stop", "--wait", "0", "--keep", release)
        self.assertEqual(code, 0, out)
        self.assertEqual(out, "kept run 500: workflow 500 (push)\n")
        self.assertEqual(self.cancels(), [])
        self.assertEqual(self.states()[release], "active")
        # It stays on until an `off` without it.
        self.cli("off")
        self.assertEqual(self.states()[release], "disabled_manually")
        self.gh(workflows=workflows, deny=["enable"])
        code, out = self.cli("off", "--keep", release)
        self.assertEqual(code, 1, out)
        self.assertIn(f"could not switch on {release}, which this task needs: gh:", out)

    def test_hosted_ci_check_and_stop_have_nothing_to_stop(self):
        cases = {
            "not on GitHub": ("https://gitlab.com/owner/project.git", "", CI),
            "hosted CI wanted": (GITHUB, "- Wanted: hosted CI\n", CI),
            "wanted, also with a no": (GITHUB, f"{NOT_WANTED}Wanted: hosted CI\n", CI),
            "no workflow on push": (GITHUB, "", "on:\n  workflow_call:\n"),
        }
        self.gh(runs={self.head: [run(1, self.head, 5)]}, workflows=[flow(7, "ci.yml")])
        said = {
            "check": "no hosted run has to be stopped",
            "off": "nothing has to be switched off",
            "stop": "no hosted run has to be stopped",
        }
        for case, (url, environment, ci) in cases.items():
            with self.subTest(case):
                git(self.repo, "remote", "set-url", "origin", url)
                self.write("ENVIRONMENT.md", environment)
                self.write(".github/workflows/ci.yml", ci)
                for command, text in said.items():
                    code, out = self.cli(command)
                    self.assertEqual(code, 0, out)
                    self.assertEqual(len(out.splitlines()), 1, out)
                    self.assertIn(text, out)
        self.assertEqual(self.calls(), [])

    def test_hosted_ci_check_takes_the_remote_of_git_push(self):
        git(self.repo, "remote", "set-url", "origin", "https://gitlab.com/o/p.git")
        git(self.repo, "remote", "add", "hub", "git@github.com:owner/project.git")
        git(self.repo, "config", "branch.main.remote", "hub")
        self.assertEqual(self.cli("check")[0], 1)
        self.assertEqual(self.cli("check", "--remote", "origin")[0], 0)
        git(self.repo, "config", "remote.pushDefault", "origin")
        self.assertEqual(self.cli("check")[0], 0)
        git(self.repo, "config", "branch.main.pushRemote", "hub")
        self.assertEqual(self.cli("check")[0], 1)

    def test_hosted_ci_sees_every_address_that_a_push_goes_to(self):
        add = ("remote", "set-url", "--add", "--push", "origin")
        git(self.repo, *add, "https://gitlab.com/owner/project.git")
        code, out = self.cli("check")
        self.assertEqual((code, "not on GitHub" in out), (0, True), out)
        git(self.repo, *add, GITHUB)
        code, out = self.cli("check")
        self.assertEqual(code, 1, out)
        self.assertIn("ask the user once before this push", out)

    def test_hosted_ci_could_not_run(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        code, out = self.cli("check", cwd=outside)
        self.assertEqual(code, 2, out)
        self.assertIn("hosted_ci.py: error:", out)
        code, out = self.cli("stop", "--remote", "nosuch")
        self.assertEqual(code, 2, out)
        self.assertIn("nosuch", out)
        code, out = self.cli("stop", "--wait", "0")
        self.assertEqual((code, "gh is not installed" in out), (2, True), out)

    def test_hosted_ci_stop_cancels_new_runs_and_leaves_older_ones(self):
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "second")
        first, head = self.head, git(self.repo, "rev-parse", "HEAD")
        self.gh(
            runs={
                head: [
                    run(11, head, 5),
                    run(12, head, 30, status="queued", event="pull_request"),
                    run(13, head, 600),
                    run(14, head, 5, status="completed"),
                    run(15, head, 5, event="workflow_dispatch"),
                ],
                first: [run(21, first, 20, status="waiting"), run(22, first, 900)],
            }
        )
        code, out = self.cli("stop", "HEAD", "HEAD~1", "--wait", "1")
        self.assertEqual(code, 0, out)
        self.assertIn("cancelled run 11: workflow 11 (push)", out)
        self.assertIn("cancelled run 12: workflow 12 (pull_request)", out)
        self.assertNotIn("no hosted run started", out)
        self.assertIn("left run 13: workflow 13 (push), created ", out)
        self.assertIn("left run 22: workflow 22 (push), created ", out)
        self.assertNotIn("run 15", out)
        expected = [
            f"repos/owner/project/actions/runs/{n}/cancel" for n in (11, 12, 21)
        ]
        self.assertEqual(self.cancels(), expected)
        self.assertEqual(self.switches(), [], "only after Not wanted: hosted CI")
        listing = f"repos/owner/project/actions/runs?head_sha={head}&per_page=100"
        self.assertIn(["api", "--hostname", "github.com", listing], self.calls())

    def test_hosted_ci_ssh_alias_and_www_github_count_as_github(self):
        stand_in = self.bin / "ssh"
        log = self.tmp / "ssh-calls.txt"
        stand_in.write_text(
            "#!/bin/sh\n"
            f'echo "$*" >> {log}\n'
            'if [ "$2" = github-work ]; then echo "hostname github.com"; '
            'else echo "hostname $2"; fi\n'
        )
        stand_in.chmod(0o755)
        asks = "ask the user once before this push"
        for url in (
            "git@github-work:owner/project.git",
            "ssh://git@github-work/owner/project.git",
            "https://www.github.com/owner/project",
        ):
            git(self.repo, "remote", "set-url", "origin", url)
            code, out = self.cli("check")
            self.assertEqual((code, asks in out), (1, True), url + out)
        self.assertEqual(log.read_text().splitlines(), ["-G github-work"] * 2)
        stand_in.unlink()  # without ssh, the alias is only a name
        git(self.repo, "remote", "set-url", "origin", "git@github-work:owner/p.git")
        code, out = self.cli("check")
        self.assertEqual(code, 0, out)
        self.assertIn("origin is not on GitHub", out)

    def test_hosted_ci_stop_keeps_workflow_that_was_asked_for(self):
        self.write(".github/workflows/release.yml", "on:\n  push:\n    tags: [v*]\n")
        release = ".github/workflows/release.yml"
        self.gh(
            runs={
                self.head: [
                    run(61, self.head, 5),
                    run(62, self.head, 5, path=release),
                ]
            }
        )
        code, out = self.cli("stop", "--wait", "0", "--keep", "release.yml")
        self.assertEqual(code, 2, out)
        self.assertIn("--keep release.yml: no workflow file in .github/workflows", out)
        self.assertEqual(self.calls(), [])
        code, out = self.cli("stop", "--wait", "0", "--keep", "./" + release)
        self.assertEqual(code, 0, out)
        self.assertIn("kept run 62: workflow 62 (push)", out)
        self.assertIn("cancelled run 61", out)
        self.assertEqual(self.cancels(), ["repos/owner/project/actions/runs/61/cancel"])

    def test_hosted_ci_stop_without_a_new_run_changes_nothing(self):
        self.gh(
            runs={
                self.head: [
                    run(31, self.head, 600),
                    run(32, self.head, 5, status="completed"),
                ]
            }
        )
        code, out = self.cli("stop", "--wait", "0")
        self.assertEqual(code, 0, out)
        left, started = out.splitlines()
        self.assertEqual(started, "no hosted run started")
        self.assertTrue(left.startswith("left run 31: workflow 31 (push), created "))
        self.assertTrue(left.endswith(" before this push"), left)
        self.assertEqual(self.cancels(), [])

    def test_hosted_ci_stop_says_which_run_it_could_not_cancel(self):
        self.gh(
            runs={self.head: [run(41, self.head, 5), run(42, self.head, 5)]},
            fail_cancel=[41],
        )
        code, out = self.cli("stop", "--wait", "0")
        self.assertEqual(code, 1, out)
        self.assertIn(
            "could not cancel run 41: workflow 41 (push): gh: Cannot cancel", out
        )
        self.assertIn("cancelled run 42", out)

    def test_hosted_ci_stop_waits_for_runs_that_start_later(self):
        late = run(51, self.head, 0, from_call=3)
        self.gh(runs={self.head: [late]})
        hosted_ci = load()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        out = io.StringIO()
        times = {"POLL_SECONDS": 0.05, "QUIET_SECONDS": 0.3}
        with (
            mock.patch.multiple(hosted_ci, **times),
            redirect_stdout(out),
            redirect_stderr(out),
        ):
            began = time.monotonic()
            code = hosted_ci.main(["stop", "--wait", "30"])
            took = time.monotonic() - began
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("cancelled run 51", out.getvalue())
        self.assertLess(
            took, 10, "it ends a while after the last new run, not at --wait"
        )
        listings = [call for call in self.calls() if "POST" not in call]
        self.assertGreater(len(listings), 3)

    def wait(self) -> tuple[int, str]:
        hosted_ci = load()
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        out = io.StringIO()
        times = {"POLL_SECONDS": 0.05, "QUIET_SECONDS": 0.3}
        with (
            mock.patch.multiple(hosted_ci, **times),
            redirect_stdout(out),
            redirect_stderr(out),
        ):
            code = hosted_ci.main(["wait", "--timeout", "30"])
        return code, out.getvalue()

    def test_hosted_ci_wait_gives_the_result_of_the_runs_of_the_push(self):
        ends = {"ends_at_call": 3, "ends_as": "success"}
        late = run(82, self.head, 0, from_call=2, **ends)
        by_hand = run(83, self.head, 0, event="workflow_dispatch")
        self.gh(runs={self.head: [run(81, self.head, 5, **ends), late, by_hand]})
        code, out = self.wait()
        self.assertEqual(code, 0, out)
        self.assertIn("success: run 81: workflow 81 (push)", out)
        self.assertIn("success: run 82: workflow 82 (push)", out)
        self.assertNotIn("run 83", out)
        failed = run(84, self.head, 5, ends_at_call=2, ends_as="failure")
        self.gh(runs={self.head: [run(81, self.head, 5, **ends), failed]})
        code, out = self.wait()
        self.assertEqual(code, 1, out)
        self.assertIn("failure: run 84: workflow 84 (push)", out)
        self.assertEqual(self.cancels(), [])
        skipped = {"ends_at_call": 1, "ends_as": "skipped"}
        self.gh(runs={self.head: [run(85, self.head, 5, **skipped)]})
        code, out = self.wait()
        self.assertEqual(code, 1, out)
        self.assertIn("no hosted run of this commit succeeded", out)
        code, out = self.cli("wait", "--timeout", "0")
        self.assertEqual(code, 1, out)
        git(self.repo, "remote", "set-url", "origin", "https://example.com/a/b.git")
        code, out = self.cli("wait")
        self.assertEqual(code, 2, out)
        self.assertIn("origin is not on GitHub", out)


if __name__ == "__main__":
    unittest.main()
