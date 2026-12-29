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
# Answers like `gh api` from STATE: runs by head_sha, each visible from its "from_call"-th
# listing on; a cancelled run is completed afterwards.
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
if not path.startswith("repos/" + state["repo"] + "/actions/runs"):
    sys.exit("gh: Not Found (HTTP 404)")
if "POST" in args:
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
        **more,
    }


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

    def gh(self, runs=None, logged_in=True, fail_cancel=()) -> None:
        """Put the stand-in for gh on PATH."""
        state = {
            "repo": "owner/project",
            "runs": runs or {},
            "logged_in": logged_in,
            "fail_cancel": list(fail_cancel),
            "cancelled": [],
            "listings": 0,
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

    def test_hosted_ci_wanted_by_a_line_in_environment_md(self):
        wanted = runpy.run_path(str(SCRIPT))["wanted"]
        self.assertFalse(wanted(self.repo))
        for line in (
            "Wanted: hosted CI",
            "- wanted: Hosted CI",
            "* WANTED:  hosted ci ",
            "1. Wanted: hosted CI",
        ):
            self.write("ENVIRONMENT.md", f"# Environment\n\n{line}\n")
            self.assertTrue(wanted(self.repo), line)
        for line in (
            "Not wanted: hosted CI",
            "Hosted CI is not wanted",
            "Wanted: hosted CI for releases",
        ):
            self.write("ENVIRONMENT.md", f"# Environment\n\n{line}\n")
            self.assertFalse(wanted(self.repo), line)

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

    def test_hosted_ci_check_refuses_a_push_that_gh_cannot_stop(self):
        asks = "ask the user before this push: it starts .github/workflows/ci.yml on GitHub"
        code, out = self.cli("check")
        self.assertEqual(code, 1, out)
        self.assertIn(asks, out)
        self.assertIn("gh is not installed", out)
        self.gh(logged_in=False)
        code, out = self.cli("check")
        self.assertEqual(code, 1, out)
        self.assertIn(asks, out)
        self.assertIn("gh is not logged in for github.com", out)
        self.assertEqual(self.calls(), [["auth", "status", "--hostname", "github.com"]])

    def test_hosted_ci_check_lets_a_push_go_that_gh_can_stop(self):
        self.gh()
        code, out = self.cli("check")
        self.assertEqual(code, 0, out)
        self.assertIn(".github/workflows/ci.yml", out)
        self.assertIn("hosted_ci.py stop", out)

    def test_hosted_ci_check_and_stop_have_nothing_to_stop(self):
        cases = {
            "not on GitHub": ("https://gitlab.com/owner/project.git", "", CI),
            "hosted CI wanted": (GITHUB, "- Wanted: hosted CI\n", CI),
            "no workflow on push": (GITHUB, "", "on:\n  workflow_call:\n"),
        }
        self.gh(runs={self.head: [run(1, self.head, 5)]})
        for case, (url, environment, ci) in cases.items():
            with self.subTest(case):
                git(self.repo, "remote", "set-url", "origin", url)
                self.write("ENVIRONMENT.md", environment)
                self.write(".github/workflows/ci.yml", ci)
                for command in ("check", "stop"):
                    code, out = self.cli(command)
                    self.assertEqual(code, 0, out)
                    self.assertEqual(len(out.splitlines()), 1, out)
                    self.assertIn("no hosted run has to be stopped", out)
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
        asks = "ask the user before this push"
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


if __name__ == "__main__":
    unittest.main()
