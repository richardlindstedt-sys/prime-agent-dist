#!/usr/bin/env python3
"""Tests for commit_guard.py."""

from __future__ import annotations

from datetime import datetime
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parent
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))
CONTRACT_DIR = SKILL_DIR.parent / "agentic-code-qa"
if str(CONTRACT_DIR) not in sys.path:
    sys.path.insert(0, str(CONTRACT_DIR))

import commit_guard  # noqa: E402
import contract  # noqa: E402

SCRIPT = SKILL_DIR / "commit_guard.py"
CONTRACT = commit_guard.CONTRACT_SCRIPT
GIT_REDIRECTS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CEILING_DIRECTORIES",
    "GIT_CONFIG",
)


def git(cwd: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "Test User")
    git(path, "config", "user.email", "test@example.invalid")
    git(path, "config", "commit.gpgsign", "false")
    return path


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class Base(unittest.TestCase):
    def setUp(self):
        env = {k: v for k, v in os.environ.items() if k not in GIT_REDIRECTS}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        os.environ["HOME"] = str(self.tmp)
        self.repo = init_repo(self.tmp / "repo")
        for name in commit_guard.COMMIT_HOOKS:
            (self.repo / ".git" / "hooks" / name).unlink(missing_ok=True)

    def cli(self, *args: str, repo: Path | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = commit_guard.main(["--repo", str(repo or self.repo), *args])
        return code, out.getvalue(), err.getvalue()

    def ok(self, *args: str, repo: Path | None = None) -> str:
        code, out, err = self.cli(*args, repo=repo)
        self.assertEqual(code, 0, out + err)
        return out + err

    def blocked(self, *args: str, repo: Path | None = None) -> str:
        code, out, err = self.cli(*args, repo=repo)
        self.assertEqual(code, 1, out + err)
        return out + err

    def commit(self, repo: Path | None = None, message: str = "commit") -> None:
        git(repo or self.repo, "commit", "-q", "-m", message)

    def code_before(self) -> None:
        """A commit with source code. Without one, a task starts a new project, and its
        contract asks for the whole pipeline."""
        write(self.repo / "old.py", "")
        git(self.repo, "add", "old.py")
        self.commit(message="before")

    def tree(self, rev: str = "HEAD", repo: Path | None = None) -> str:
        return git(repo or self.repo, "rev-parse", f"{rev}^{{tree}}").strip()

    def review(self, verdict: str = "approved", repo: Path | None = None) -> str:
        tree = git(repo or self.repo, "write-tree").strip()
        args = ("--tree", tree, "--reviewer", "qa-correctness", "--verdict", verdict)
        return self.ok("review", "reviewed", *args, "--summary", "read all", repo=repo)

    def contract(self, *args: str) -> subprocess.CompletedProcess[str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = contract.main(["--repo", str(self.repo), *args])
        return subprocess.CompletedProcess(args, code, out.getvalue(), err.getvalue())

    def json(self, *args: str, repo: Path | None = None) -> dict:
        _, out, _ = self.cli("--json", *args, repo=repo)
        return json.loads(out)

    def record_worktree(self, repo: Path | None = None) -> str:
        """Record the files as they are and return the tree id."""
        return self.json("record", "reviewed", "--worktree", repo=repo)["index_tree"]

    def say(self, label: str, tree: str, verdict: str, summary: str = "read all"):
        args = ("--tree", tree, "--reviewer", "qa", "--verdict", verdict)
        return self.ok("review", label, *args, "--summary", summary)

    def git_files(self) -> dict[str, bytes]:
        """Everything in the Git directory except the guard's own folder."""
        base = self.repo / ".git"
        return {
            path.relative_to(base).as_posix(): path.read_bytes()
            for path in base.rglob("*")
            if path.is_file() and commit_guard.GUARD_DIR not in path.parts
        }

    def start(self, *args: str) -> subprocess.Popen[bytes]:
        """Run the script beside this process."""
        proc = subprocess.Popen(
            [sys.executable, "-B", str(SCRIPT), *args],
            cwd=self.repo,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc

    def wait_for(self, done) -> None:
        end = time.monotonic() + 30
        while not done():
            self.assertLess(time.monotonic(), end, "waited too long")
            time.sleep(0.02)

    def stub_contract(self, ok: bool = False, first: str = "", **report) -> None:
        """Replace the contract checker by one that gives this report.

        The checker runs the Python code in `first` before that.
        """
        data = {
            "ok": ok,
            "path": ".prime/agent/contracts/2026-01-02-stub.json",
            "open": [],
            "criteria": [],
            "markdown": "stub report",
            "warnings": [],
            "gaps": [],
            "only_blocked": False,
            **report,
        }
        text = f"import sys\n{first}\nprint({json.dumps(data)!r})\n"
        text += f"sys.exit({int(not ok)})\n"
        script = write(self.tmp / "stub" / "contract.py", text)
        patcher = mock.patch.object(commit_guard, "CONTRACT_SCRIPT", script)
        patcher.start()
        self.addCleanup(patcher.stop)


class RecordVerifyTests(Base):
    def setUp(self):
        super().setUp()
        write(self.repo / "app.md", "print(1)\n")
        git(self.repo, "add", "app.md")
        self.commit()
        write(self.repo / "app.md", "print(2)\n")
        git(self.repo, "add", "app.md")

    def test_record_verify_commit_check(self):
        out = self.ok("record", "reviewed")
        tree = git(self.repo, "write-tree").strip()
        self.assertIn(f"index tree {tree}", out)
        self.assertNotIn("reviewer", out)  # documentation needs none
        path = Path(
            git(
                self.repo, "rev-parse", "--git-path", "prime-agent-guard/reviewed.json"
            ).strip()
        )
        record = json.loads((self.repo / path).read_text(encoding="utf-8"))
        self.assertEqual(record["index_tree"], tree)
        self.assertEqual(record["head"], git(self.repo, "rev-parse", "HEAD").strip())
        self.assertEqual(git(self.repo, "status", "--porcelain"), "M  app.md\n")
        out = self.ok("verify", "reviewed", "--no-contract", "docs-only test commit")
        self.assertIn("No contract: docs-only test commit", out)
        self.assertIn("M app.md", out)
        self.assertIn("OK: commit now with plain `git commit`", out)
        self.assertEqual(git(self.repo, "write-tree").strip(), tree)
        self.commit()
        out = self.ok("check-commit", "reviewed")
        self.assertIn("OK: the commit is the recorded snapshot.", out)

    def test_missing_basic_checks_are_named_but_block_nothing(self):
        def commit(name: str, text: str) -> str:
            write(self.repo / name, text)
            git(self.repo, "add", "-A")
            self.ok("record", "reviewed")
            self.ok("verify", "reviewed", "--no-contract", "documents")
            self.commit()
            return self.ok("check-commit", "reviewed")

        write(self.repo / "app.py", "x = 1\n")
        git(self.repo, "add", "-A")
        self.commit()
        out = commit("notes.md", "one\n")
        names = "linter for Python, type checker for Python, tests, whitespace check, "
        names += "link check, secret scan"
        self.assertIn(f"Note: the project lacks these basic checks: {names}.", out)
        self.assertIn("if a push follows and the user was not yet asked, ask", out)
        skip = "Skip the question when nobody can answer or the repository belongs to "
        self.assertIn(f"{skip}others.", out)
        head = git(self.repo, "rev-parse", "HEAD").strip()
        self.assertRegex(out, rf"--commit {head[:7]}\w* --outgoing <remote>")
        script = SKILL_DIR.parent / "delivery-pipeline" / "supply_chain.py"
        self.assertTrue(script.is_file())
        self.assertIn(f"{script.parent.name}/{script.name}", out)
        code, text, _ = self.cli("check-commit", "reviewed", "--json")
        data = json.loads(text)
        self.assertEqual((code, data["missing_checks"]), (0, names.split(", ")))
        # A failure of the search is not a failure of the commit.
        with mock.patch.object(commit_guard, "SCAN_SCRIPT", self.tmp / "none"):
            out = self.ok("check-commit", "reviewed")
        self.assertIn("did not look for missing checks: FileNotFoundError", out)
        self.assertIn("--outgoing <remote>", out)
        declined = "secret scan, linter, tests, whitespace check, link check"
        out = commit("ENVIRONMENT.md", f"Not wanted: {declined}\n")
        self.assertIn("basic checks: type checker for Python.", out)
        # A no to the check says nothing about the look before a push.
        self.assertIn("--outgoing <remote>", out)
        declined += ", secret scan before a push"
        out = commit("ENVIRONMENT.md", f"Not wanted: {declined}\n")
        self.assertNotIn("--outgoing", out)
        write(self.repo / "mypy.ini", "")
        git(self.repo, "add", "-A")
        self.commit()
        self.assertNotIn("Note:", commit("notes.md", "two\n"))
        # Any file can hold a secret, also where no check is recommended.
        for name in ("app.py", "mypy.ini", "ENVIRONMENT.md"):
            git(self.repo, "rm", "-q", name)
        self.commit()
        out = commit("notes.md", "three\n")
        # Documents only: no secret scan is recommended, but the checks of their text.
        self.assertIn("lacks these basic checks: whitespace check, link check.", out)
        self.assertIn(
            "looks for secrets. For a push without it, run this first: py", out
        )

    def test_changed_index_blocks_until_rerecorded(self):
        self.ok("record", "reviewed")
        self.ok("record", "qa")
        write(self.repo / "extra.md", "x = 1\n")
        git(self.repo, "add", "extra.md")
        out = self.blocked("verify", "reviewed", "qa", "--no-contract", "test")
        self.assertIn("index tree differs from the 'reviewed' record", out)
        self.assertIn("index tree differs from the 'qa' record", out)
        self.assertIn("(different: extra.md)", out)
        self.assertIn("BLOCKED: do not commit.", out)
        out = self.ok("record", "reviewed")
        self.assertIn("Replaced the previous 'reviewed' record", out)
        self.blocked("verify", "reviewed", "qa", "--no-contract", "test")
        self.ok("verify", "reviewed", "--no-contract", "test")

    def test_unstaged_changes_do_not_change_the_snapshot(self):
        self.ok("record", "reviewed")
        write(self.repo / "app.md", "print(3)\n")
        write(self.repo / "untracked.md", "y = 2\n")
        self.ok("verify", "reviewed", "--no-contract", "test")

    def test_missing_record_and_bad_input(self):
        self.assertIn(
            "no record for label 'reviewed'",
            self.blocked("verify", "reviewed", "--no-contract", "x"),
        )
        self.assertIn("invalid label", self.blocked("record", "../escape"))
        self.assertIn(
            "non-empty reason", self.blocked("verify", "reviewed", "--no-contract", " ")
        )
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            commit_guard.main(["--repo", str(self.repo), "verify", "reviewed"])
        self.assertEqual(ctx.exception.code, 2)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            commit_guard.main(["verify", "x", "--contract", "a", "--no-contract", "b"])

    def test_check_commit_detects_breach(self):
        self.ok("record", "reviewed")
        self.ok("verify", "reviewed", "--no-contract", "test")
        write(self.repo / "hook-added.md", "z = 3\n")
        git(self.repo, "add", "hook-added.md")
        self.commit()
        out = self.blocked("check-commit", "reviewed")
        self.assertIn(
            "committed tree differs from recorded snapshot: pre-commit-review breach; stop push",
            out,
        )
        self.assertIn(
            "invalid revision",
            self.blocked("check-commit", "reviewed", "--rev=--all"),
        )
        self.assertIn(
            "cannot resolve", self.blocked("check-commit", "reviewed", "--rev", "nope")
        )

    def test_check_commit_rev_option(self):
        self.ok("record", "reviewed")
        self.ok("verify", "reviewed", "--no-contract", "test")
        self.commit()
        write(self.repo / "later.md", "w = 4\n")
        git(self.repo, "add", "later.md")
        self.commit()
        self.blocked("check-commit", "reviewed")
        self.ok("check-commit", "reviewed", "--rev", "HEAD~1")

    def test_unmerged_entries_block(self):
        base = git(self.repo, "rev-parse", "HEAD").strip()
        self.commit(message="feature")
        git(self.repo, "checkout", "-q", "-b", "other", base)
        write(self.repo / "app.md", "print(9)\n")
        git(self.repo, "commit", "-q", "-am", "other")
        git(self.repo, "merge", "-q", "main", check=False)
        self.assertTrue(git(self.repo, "ls-files", "-u"))
        self.assertIn(
            "unmerged index entries: app.md", self.blocked("record", "reviewed")
        )
        self.assertIn(
            "unmerged index entries: app.md",
            self.blocked("verify", "reviewed", "--no-contract", "x"),
        )

    def test_commit_without_a_passed_verify_is_reported(self):
        self.ok("record", "reviewed")
        self.commit()
        out = self.blocked("check-commit", "reviewed")
        self.assertIn("`verify reviewed` did not pass before this commit", out)

    def test_amended_commit_needs_the_amend_option(self):
        self.ok("record", "reviewed")
        self.ok("verify", "reviewed", "--no-contract", "test")
        git(self.repo, "commit", "-q", "--amend", "-m", "rewritten")
        out = self.blocked("check-commit", "reviewed")
        self.assertIn("(amended, or committed elsewhere); stop push", out)
        write(self.repo / "app.md", "print(3)\n")
        git(self.repo, "add", "app.md")
        self.ok("record", "reviewed")
        out = self.ok(
            "verify", "reviewed", "--no-contract", "test", "--amend", "user asked"
        )
        self.assertIn("plain `git commit --amend`", out)
        git(self.repo, "commit", "-q", "--amend", "-m", "rewritten again")
        self.ok("check-commit", "reviewed")

    def test_unusual_names_are_quoted(self):
        for name in (b"bad\xff.md", b"two\nlines.md"):
            write(self.repo / os.fsdecode(name), "text\n")
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")
        out = self.ok("verify", "reviewed", "--no-contract", "docs")
        self.assertIn("  A 'bad\\udcff.md'\n", out)
        self.assertIn("  A 'two\\nlines.md'\n", out)
        out.encode()

    def test_a_system_error_is_reported_without_a_traceback(self):
        write(self.repo / ".git" / commit_guard.GUARD_DIR, "not a folder\n")
        self.assertIn("commit_guard.py: error: ", self.blocked("record", "reviewed"))

    def test_nothing_staged_blocks(self):
        self.commit()
        self.ok("record", "reviewed")
        self.assertIn(
            "nothing is staged to commit",
            self.blocked("verify", "reviewed", "--no-contract", "test"),
        )


class ReviewTests(Base):
    def setUp(self):
        super().setUp()
        self.code_before()
        write(self.repo / "app.py", "print(1)\n")
        proc = self.contract("new", "task", "--title", "Task", "--criterion", "works")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self.contract("set", "task", "c1", "passed", "--evidence", "tests pass")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")

    def test_code_needs_a_verdict_on_the_exact_tree(self):
        verify = ("verify", "reviewed", "--contract", "task")
        self.assertIn("staged code has no review verdict", self.blocked(*verify))
        args = ("--reviewer", "qa", "--verdict", "approved", "--summary", "ok")
        out = self.blocked("review", "reviewed", "--tree", "0" * 40, *args)
        self.assertIn("review the recorded tree", out)
        self.review()
        self.assertIn("Approved in the 'reviewed' record by qa", self.ok(*verify))
        # Recording the same snapshot again keeps the verdict; a new one drops it.
        self.assertIn("verdicts still apply", self.ok("record", "reviewed"))
        self.ok(*verify)
        write(self.repo / "app.py", "print(2)\n")
        git(self.repo, "add", "app.py")
        self.ok("record", "reviewed")
        self.assertIn("staged code has no review verdict", self.blocked(*verify))

    def test_a_finding_that_comes_after_the_commit_is_not_lost(self):
        self.review()
        self.ok("verify", "reviewed", "--contract", "task")
        self.commit()
        self.ok("check-commit", "reviewed")
        tree = git(self.repo, "rev-parse", "HEAD^{tree}").strip()
        said = ("--verdict", "changes-requested", "--summary", "injection in x")
        self.ok("review", "--tree", tree, "--reviewer", "security", *said)
        path = self.repo / ".git/prime-agent-guard/reviewed.json"
        before = path.read_text()
        self.assertIn("reviewer: security: injection in x", self.ok("record"))
        # Another task does not take it over, but says so.
        path.write_text(before)
        self.contract("new", "next", "--title", "Next", "--criterion", "works")
        write(self.repo / "next.py", "print(1)\n")
        git(self.repo, "add", "-A")
        out = self.ok("record", "reviewed")
        self.assertIn("Findings of an earlier task", out)
        self.assertNotIn("name them to the reviewer", out)

    def test_open_findings_block_unless_the_user_excepts_them(self):
        verify = ("verify", "reviewed", "--contract", "task")
        self.review("changes-requested")
        self.assertIn("unresolved review findings", self.blocked(*verify))
        out = self.ok(*verify, "--review-exception", "user accepts the finding")
        self.assertIn("user-authorized exception: user accepts the finding", out)
        # The exception never replaces a missing review.
        write(self.repo / "app.py", "print(2)\n")
        git(self.repo, "add", "app.py")
        self.ok("record", "reviewed")
        self.assertIn(
            "staged code has no review verdict",
            self.blocked(*verify, "--review-exception", "user accepts"),
        )

    def test_the_user_can_skip_the_review(self):
        verify = ("verify", "reviewed", "--contract", "task")

        def skip():
            tree = git(self.repo, "write-tree").strip()
            said = ("--verdict", "skipped", "--summary", "ship it, I looked myself")
            return self.ok("review", "--tree", tree, "--reviewer", "user", *said)

        self.assertIn("only the user can decide to skip it", self.blocked(*verify))
        self.assertIn("this was not reviewed", skip())
        out = self.ok(*verify)
        self.assertIn('NOT REVIEWED, because the user decided so: "ship it', out)
        self.assertNotIn("Approved", out)
        # It is about this code only.
        write(self.repo / "app.py", "print(2)\n")
        git(self.repo, "add", "app.py")
        self.assertNotIn("already reviewed", self.ok("record", "reviewed"))
        self.assertIn("staged code has no review verdict", self.blocked(*verify))
        # Findings are not forgotten when only some of them were fixed.
        self.review("changes-requested")
        write(self.repo / "app.py", "print(3)\n")
        git(self.repo, "add", "app.py")
        self.ok("record", "reviewed")
        self.ok("record", "reviewed")
        skip()
        self.assertIn("without a new look after the findings of", self.ok(*verify))
        # The user can also want the commit despite the findings.
        self.review("changes-requested")
        self.assertIn("unresolved review findings", self.blocked(*verify))
        skip()
        out = self.ok(*verify)
        self.assertIn("NOT REVIEWED", out)
        self.assertIn("unresolved review findings", out)
        # Once somebody looks at it after all, their verdict counts.
        self.review()
        self.assertNotIn("NOT REVIEWED", self.ok(*verify))
        skip()
        self.ok(*verify)
        self.commit()
        self.ok("check-commit", "reviewed")
        ((commit, words),) = commit_guard.skipped_commits(self.repo).items()
        self.assertEqual(commit, git(self.repo, "rev-parse", "HEAD").strip())
        self.assertEqual(words, '"ship it, I looked myself"')
        # A review of the commit itself ends that.
        self.ok("record", "reviewed")
        self.review()
        self.cli("check-commit", "reviewed")
        self.assertEqual(commit_guard.skipped_commits(self.repo), {})

    def note(self, reviewer: str, *texts: str, verdict: str = "approved") -> str:
        """Store a verdict on the staged files with these follow-ups."""
        tree = git(self.repo, "write-tree").strip()
        by = ("--tree", tree, "--reviewer", reviewer, "--summary", "s")
        noted = [part for text in texts for part in ("--follow-up", text)]
        return self.ok("review", *by, "--verdict", verdict, *noted)

    def stage_code(self, text: str) -> str:
        write(self.repo / "app.py", f"{text}\n")
        git(self.repo, "add", "-A")
        return self.ok("record")

    def follow_ups(self) -> list[str]:
        return self.json("record").get("follow_ups", [])

    def second_contract(self) -> None:
        self.contract("new", "second", "--title", "Second", "--criterion", "works")

    def lead(self, until: str) -> None:
        """Let next_step.py lead the task to this ending."""
        script = [sys.executable, "-B", str(commit_guard.NEXT_SCRIPT)]
        options = ["--contract", "task", "--until", until]
        subprocess.run(
            [*script, "--repo", str(self.repo), *options],
            capture_output=True,
            check=True,
        )

    def test_follow_ups_do_not_block_and_are_not_forgotten(self):
        texts = ("names with emoji are cut", "slow at 1M")
        self.note("qa", *texts, verdict="changes-requested")
        self.stage_code("print(2)")
        # The second review looks only at the fix, so it does not name them again.
        self.note("qa")
        kept = f"final answer: {'; '.join(texts)}\n"
        verify = ("verify", "--contract", "task")
        self.assertNotIn("Follow-ups", self.ok(*verify))
        self.assertEqual(self.json(*verify)["follow_ups"], list(texts))
        git(self.repo, "commit", "-q", "-m", "work")
        self.assertIn(kept, self.ok("check-commit"))
        self.assertEqual(self.json("check-commit")["follow_ups"], list(texts))
        # The next change starts without them.
        self.stage_code("print(3)")
        self.assertNotIn("Follow-ups", self.blocked("check-commit"))
        record = commit_guard.load_record(self.repo, "reviewed")
        self.assertFalse({"follow_ups", "rounds"} & set(record))

    def test_follow_ups_of_one_task_add_up(self):
        self.note("qa", "slow at 1M", "names are cut", verdict="changes-requested")
        self.note("security", "no rate limit")
        self.stage_code("print(2)")
        self.note("qa", "no help text", "names are cut")
        self.assertEqual(
            self.follow_ups(),
            ["slow at 1M", "names are cut", "no rate limit", "no help text"],
        )

    def test_the_last_step_names_the_follow_ups_after_a_commit(self):
        self.note("qa", "slow at 1M")
        self.lead("commit")
        self.ok("verify", "--contract", "task")
        self.commit()
        out = self.ok("check-commit")
        self.assertIn("\nDONE: ", out)
        self.assertEqual(out.count("slow at 1M"), 1)

    def test_follow_ups_are_not_lost_between_the_commit_and_the_push(self):
        self.note("qa", "slow at 1M")
        self.lead("push")
        git(self.repo, "remote", "add", "origin", str(self.tmp / "none"))
        self.ok("verify", "--contract", "task")
        self.commit()
        out = self.ok("check-commit")
        self.assertIn("NEXT STEP: push", out)
        self.assertNotIn("slow at 1M", out)
        # The commit itself is recorded for a late review.
        self.assertEqual(self.follow_ups(), ["slow at 1M"])
        # Something else is committed before the push.
        write(self.repo / "README.md", "One\n")
        git(self.repo, "add", "-A")
        self.commit()
        write(self.repo / "README.md", "Two\n")
        git(self.repo, "add", "-A")
        self.assertIn(
            "Follow-ups of an earlier task that did not come to its last step; list "
            "them in the final answer too: slow at 1M\n",
            self.ok("record"),
        )
        self.assertEqual(self.follow_ups(), [])

    def test_a_contract_that_goes_on_after_its_commit_keeps_the_follow_ups(self):
        self.note("qa", "slow at 1M", verdict="changes-requested")
        self.stage_code("print(2)")
        self.note("qa")
        self.commit()
        # For a merge of what others pushed, for example.
        self.contract("add", "task", "--criterion", "works together")
        self.stage_code("print(3)")
        record = self.json("record")
        self.assertEqual(record["follow_ups"], ["slow at 1M"])
        self.assertNotIn("rounds", record)

    def test_a_failed_check_of_the_commit_names_the_follow_ups_too(self):
        self.note("qa", "slow at 1M")
        self.commit()
        self.assertIn("final answer: slow at 1M\n", self.blocked("check-commit"))

    def test_follow_ups_under_another_label_count_for_the_same_files(self):
        tree = self.json("record", "qa")["index_tree"]
        by = ("--tree", tree, "--reviewer", "ux", "--summary", "s")
        self.ok("review", "qa", *by, "--verdict", "approved", "--follow-up", "too wide")
        self.note("qa", "slow at 1M")
        both = ["slow at 1M", "too wide"]
        self.ok("record", "--worktree")
        self.assertEqual(self.json("finish")["follow_ups"], both)
        self.ok("verify", "--contract", "task")
        self.commit()
        self.assertEqual(self.json("check-commit")["follow_ups"], both)

    def test_follow_ups_end_with_their_task(self):
        self.note("qa", "slow at 1M")
        # More evidence, or a commit without the contract, is still the same task.
        self.contract("set", "task", "c1", "passed", "--evidence", "tests pass again")
        self.stage_code("print(1)")
        self.assertEqual(self.follow_ups(), ["slow at 1M"])
        git(self.repo, "reset", "-q", "--", ".prime")
        self.assertEqual(self.follow_ups(), ["slow at 1M"])
        # The first task stays uncommitted and the next one begins.
        self.second_contract()
        self.assertNotIn("slow at 1M", self.stage_code("print(2)"))
        self.assertEqual(self.follow_ups(), [])

    def test_follow_ups_of_an_interrupted_task_are_named_when_they_end(self):
        self.note("qa", "slow at 1M")
        self.lead("commit")
        self.second_contract()
        out = self.stage_code("print(2)")
        self.assertIn("list them in the final answer too: slow at 1M\n", out)
        self.assertNotIn("slow at 1M", self.stage_code("print(3)"))

    def test_follow_ups_of_an_older_version_still_load(self):
        self.review()
        path = self.repo / ".git" / commit_guard.GUARD_DIR / "reviewed.json"
        record = json.loads(path.read_text())
        path.write_text(json.dumps({**record, "follow_ups": ["slow at 1M"]}))
        self.assertEqual(self.follow_ups(), ["slow at 1M"])
        self.note("qa", "names are cut")
        self.assertEqual(self.follow_ups(), ["slow at 1M", "names are cut"])
        # Such a record has no list of the contracts of its task either.
        old = {k: v for k, v in record.items() if k != "task"}
        path.write_text(json.dumps({**old, "follow_ups": ["slow at 1M"]}))
        self.second_contract()
        self.stage_code("print(2)")
        self.assertEqual(self.follow_ups(), [])
        for wrong in ({"follow_ups": [5]}, {"task": [5]}, {"task": "x"}):
            path.write_text(json.dumps({**record, **wrong}))
            self.assertIn(
                "invalid record", self.blocked("verify", "--no-contract", "x")
            )

    def test_a_replaced_record_without_a_verdict_is_not_silent(self):
        old = git(self.repo, "write-tree").strip()
        asks = (
            f"Tree {old} had no stored verdict. Did a reviewer answer about it already? "
            "Store that verdict for this tree as it was given; the next review then "
            "covers only the changes since: send it to the same reviewer. Changed since: "
            "app.py, new.py."
        )
        self.assertNotIn("no stored verdict", self.ok("record"))  # the same tree
        write(self.repo / "new.py", "x = 1\n")
        self.assertIn(asks, self.stage_code("print(2)"))
        # A stored verdict has its own line, and after a commit it is another change.
        self.review()
        self.assertNotIn("no stored verdict", self.stage_code("print(3)"))
        self.commit()
        self.assertNotIn("no stored verdict", self.stage_code("print(4)"))
        self.commit()
        # Nobody reviews documentation.
        write(self.repo / "README.md", "one\n")
        git(self.repo, "add", "-A")
        self.ok("record")
        self.assertNotIn("no stored verdict", self.stage_code("print(5)"))

    def test_review_earlier_tree_keeps_its_finding_open(self):
        verify = ("verify", "reviewed", "--contract", "task")
        first = git(self.repo, "write-tree").strip()
        self.stage_code("print(2)")
        now = git(self.repo, "write-tree").strip()
        out = self.say("reviewed", first, "changes-requested", "app.py prints 1")
        self.assertIn(
            f"Stored for earlier tree {first}, marked as earlier; tree {now} needs its "
            "own verdict.",
            out,
        )
        record = commit_guard.load_record(self.repo, "reviewed")
        said = record["earlier_reviews"][0]
        self.assertEqual(
            {key: said[key] for key in ("tree", "reviewer", "verdict", "summary")},
            {
                "tree": first,
                "reviewer": "qa",
                "verdict": "changes-requested",
                "summary": "app.py prints 1",
            },
        )
        self.assertEqual(commit_guard.open_findings(record), "qa: app.py prints 1")
        self.assertIn("has no review verdict", self.blocked(*verify))
        # The next record names it to the reviewer, and an approval of the fix ends it.
        self.assertIn("reviewer: qa: app.py prints 1", self.ok("record"))
        self.say("reviewed", now, "approved", "fixed")
        self.assertIn(
            "Approved in the 'reviewed' record by qa: fixed", self.ok(*verify)
        )
        self.assertEqual(self.json("record")["earlier_reviews"], [said])

    def test_review_earlier_tree_ends_the_verdicts_that_did_not_know_it(self):
        verify = ("verify", "reviewed", "--contract", "task")
        first = git(self.repo, "write-tree").strip()
        self.stage_code("print(2)")
        self.note("security")
        self.ok(*verify)
        out = self.say("reviewed", first, "changes-requested", "app.py prints 1")
        self.assertIn("of security no longer count", out)
        self.assertIn("has no review verdict", self.blocked(*verify))
        # A verdict of the same reviewer on the tree now counts instead.
        self.note("qa")
        self.say("reviewed", first, "changes-requested", "app.py prints 1")
        self.ok(*verify)

    def test_late_verdict_of_carried_approval_still_counts(self):
        """A carried approval is about an older tree than a late finding."""
        verify = ("verify", "reviewed", "--contract", "task")
        first = git(self.repo, "write-tree").strip()
        self.say("reviewed", first, "approved")
        self.stage_code("print(2)")
        second = git(self.repo, "write-tree").strip()
        write(self.repo / "CHANGELOG", "Fixed\n")
        self.assertIn("No new review is needed.", self.stage_code("print(1)"))
        record = commit_guard.load_record(self.repo, "reviewed")
        self.assertEqual(record["reviews"]["qa"]["tree"], first)
        self.ok(*verify)
        out = self.say("reviewed", second, "changes-requested", "print(2) is wrong")
        self.assertIn("The verdicts on tree", out)
        self.assertIn("of qa no longer count", out)
        self.assertIn("has no review verdict", self.blocked(*verify))

    def test_review_earlier_tree_approval_does_not_approve_the_tree_now(self):
        first = git(self.repo, "write-tree").strip()
        self.stage_code("print(2)")
        self.say("reviewed", first, "approved")
        record = commit_guard.load_record(self.repo, "reviewed")
        self.assertEqual(record["earlier_reviews"][0]["verdict"], "approved")
        self.assertEqual(commit_guard.open_findings(record), "")
        verify = ("verify", "reviewed", "--contract", "task")
        self.assertIn("has no review verdict", self.blocked(*verify))

    def test_review_earlier_tree_of_the_last_ten_only_and_never_skipped(self):
        trees = [git(self.repo, "write-tree").strip()]
        for number in range(2, 13):
            self.stage_code(f"print({number})")
            trees.append(git(self.repo, "write-tree").strip())
        record = commit_guard.load_record(self.repo, "reviewed")
        self.assertEqual([e["tree"] for e in record["earlier"]], trees[-2:0:-1])
        args = ("--reviewer", "qa", "--verdict", "approved", "--summary", "ok")
        for tree in (trees[0], "0" * 40):  # one too old, and one never recorded
            out = self.blocked("review", "reviewed", "--tree", tree, *args)
            self.assertIn("had no such tree before in this task", out)
            self.assertIn("review the recorded tree", out)
        self.ok("review", "reviewed", "--tree", trees[1], *args)
        user = ("--reviewer", "user", "--verdict", "skipped", "--summary", "ship it")
        out = self.blocked("review", "reviewed", "--tree", trees[1], *user)
        self.assertIn(f"store that for tree {trees[-1]}", out)

    def test_a_second_review_covers_only_the_fixes(self):
        by = ("--reviewer", "qa", "--summary", "s", "--verdict", "changes-requested")
        old = git(self.repo, "write-tree").strip()
        for number in range(2):
            out = self.ok("review", "--tree", old, *by)
            self.assertIn("Fix what blocks and nothing else", out)
            write(self.repo / "app.py", f"print({number}, 'fixed')\n")
            git(self.repo, "add", "app.py")
            new = self.ok("record")
            tree = git(self.repo, "write-tree").strip()
            self.assertIn(f"need a look: `git diff {old} {tree}`", new)
            self.assertIn("app.py", git(self.repo, "diff", "--name-only", old, tree))
            old = tree
        out = self.ok("review", "--tree", old, *by)
        self.assertIn("Still open after 2 rounds of fixes: stop patching", out)

    def test_every_record_until_the_next_verdict_names_what_changed(self):
        def look(out: str, old: str) -> None:
            tree = git(self.repo, "write-tree").strip()
            self.assertIn(
                f"Tree {old} was already reviewed, so only the changes since then and "
                f"what they affect need a look: `git diff {old} {tree}`.",
                out,
            )

        first = git(self.repo, "write-tree").strip()
        self.review("changes-requested")
        look(self.stage_code("print(2)"), first)
        second = git(self.repo, "write-tree").strip()
        # Nobody has answered about that one yet.
        out = self.stage_code("print(3)")
        look(out, first)
        self.assertIn(f"Tree {second} had no stored verdict.", out)
        look(self.stage_code("print(4)"), first)
        # The answer comes late: now that tree is the one that was looked at.
        out = self.say("reviewed", second, "changes-requested", "print(2) is wrong")
        look(out, second)
        look(self.stage_code("print(5)"), second)
        # After a commit, it is another change.
        self.review()
        self.commit()
        self.stage_code("print(6)")
        self.assertNotIn("already reviewed", self.stage_code("print(7)"))

    def test_records_of_uncommitted_files_name_what_changed_too(self):
        look = "was already reviewed, so only the changes since then and what they "
        self.say("reviewed", self.record_worktree(), "changes-requested")
        record = ("record", "reviewed", "--worktree")
        write(self.repo / "app.py", "print(2)\n")
        self.assertIn(f"{look}affect need a look: app.py.", self.ok(*record))
        write(self.repo / "new.py", "x = 1\n")
        out = self.ok(*record)
        self.assertIn(f"{look}affect need a look: app.py, new.py.", out)

    def test_another_task_starts_without_the_rounds_of_the_last_one(self):
        self.review("changes-requested")
        self.stage_code("print(2)")
        self.review()
        self.stage_code("print(3)")
        self.assertEqual(self.json("record")["rounds"], 1)
        # The first task is approved and stays uncommitted.
        self.review()
        self.second_contract()
        self.assertNotIn("Findings", self.stage_code("print(4)"))
        self.assertFalse({"rounds", "findings"} & set(self.json("record")))
        self.review("changes-requested")
        self.stage_code("print(5)")
        self.assertEqual(self.json("record")["rounds"], 1)

    def test_a_new_contract_is_no_way_around_findings(self):
        verify = ("verify", "--contract", "task")
        named = (
            "Findings that are open until a reviewer has looked again; name them to the "
            "reviewer: qa-correctness: read all\n"
        )
        for number in range(2):
            self.review("changes-requested")
            self.contract("new", f"part-{number}", "--title", "P", "--criterion", "x")
            self.assertIn(named, self.stage_code(f"print({number}, 'new')"))
            # Without a verdict in between, it does not end there either.
            self.contract("new", f"more-{number}", "--title", "P", "--criterion", "x")
            self.assertIn(named, self.stage_code(f"print({number}, 'more')"))
            self.assertEqual(self.json("record")["rounds"], number + 1)
            self.assertIn("has no review verdict", self.blocked(*verify))
        self.assertIn("stop patching", self.review("changes-requested"))
        # The user goes on without a new look: that settles nothing for later tasks.
        self.stage_code("print(3)")
        tree = git(self.repo, "write-tree").strip()
        by = ("--tree", tree, "--reviewer", "user", "--verdict", "skipped")
        self.ok("review", *by, "--summary", "ship it")
        self.second_contract()
        self.assertIn(named, self.stage_code("print(4)"))
        self.assertEqual(self.json("record")["rounds"], 3)

    def test_a_new_contract_keeps_no_approval(self):
        self.review()
        self.second_contract()
        git(self.repo, "add", "-A")
        self.assertNotIn("still applies", self.ok("record"))
        self.assertIn(
            "has no review verdict", self.blocked("verify", "--contract", "task")
        )

    def test_one_reviewer_cannot_replace_the_findings_of_another(self):
        verify = ("verify", "reviewed", "--contract", "task")
        tree = git(self.repo, "write-tree").strip()

        def say(reviewer, verdict, summary):
            args = ("--tree", tree, "--reviewer", reviewer, "--verdict", verdict)
            self.ok("review", "reviewed", *args, "--summary", summary)

        say("security", "changes-requested", "SQL injection")
        say("ux", "approved", "fine")
        self.assertIn("by security: SQL injection", self.blocked(*verify))
        say("security", "approved", "input is a constant")
        out = self.ok(*verify)
        self.assertIn("by security: input is a constant", out)
        self.assertIn("by ux: fine", out)

    def test_findings_under_another_label_block_the_same_snapshot(self):
        verify = ("verify", "reviewed", "--contract", "task")
        tree = git(self.repo, "write-tree").strip()
        self.review()
        self.ok("record", "security")

        def say(verdict, summary):
            args = ("--tree", tree, "--reviewer", "sec", "--verdict", verdict)
            self.ok("review", "security", *args, "--summary", summary)

        say("changes-requested", "SQL injection")
        out = self.blocked(*verify)
        self.assertIn("SQL injection", out)
        self.assertIn("security", out)
        say("approved", "fixed")
        self.ok(*verify)
        # Findings about an earlier snapshot do not block a later one.
        say("changes-requested", "SQL injection")
        write(self.repo / "app.py", "print(2)\n")
        git(self.repo, "add", "app.py")
        self.ok("record", "reviewed")
        self.review()
        self.ok(*verify)

    def test_a_passed_verify_ends_with_a_new_verdict_or_a_blocked_verify(self):
        verify = ("verify", "reviewed", "--contract", "task")
        self.review()
        self.ok(*verify)
        self.review("changes-requested")
        git(self.repo, "commit", "-qm", "too early")
        self.assertIn("did not pass", self.blocked("check-commit", "reviewed"))

        write(self.repo / "app.py", "print(3)\n")
        self.contract("add", "task", "--criterion", "prints 3")
        self.contract("set", "task", "c2", "passed", "--evidence", "ran it")
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")
        self.review()
        self.ok(*verify)
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        write(hook, "#!/bin/sh\n")
        hook.chmod(0o755)
        self.blocked(*verify)
        git(self.repo, "commit", "-qm", "blocked")
        self.assertIn("did not pass", self.blocked("check-commit", "reviewed"))

    def test_parallel_commands_lose_no_verdict(self):
        tree = git(self.repo, "write-tree").strip()
        names = [f"qa-{number}" for number in range(8)]
        running = []
        for name in names:
            args = ("--reviewer", name, "--verdict", "approved", "--summary", "ok")
            running.append(self.start("review", "reviewed", "--tree", tree, *args))
            running.append(self.start("record", "reviewed"))
        self.assertEqual([proc.wait(timeout=60) for proc in running], [0] * 16)
        record = commit_guard.load_record(self.repo, "reviewed")
        self.assertEqual(sorted(record["reviews"]), names)

    def test_waits_for_another_git_command_but_not_forever(self):
        lock = write(self.repo / ".git" / "index.lock", "")
        # Git before 2.98 refuses to read a locked index; every version does so here.
        stub = write(
            self.tmp / "bin" / "git",
            f'#!/bin/sh\ncase " $* " in *" write-tree "*) if [ -e \'{lock}\' ]; then\n'
            "echo \"fatal: Unable to create 'index.lock': File exists.\" >&2; exit 128\n"
            f"fi;; esac\nexec '{shutil.which('git')}' \"$@\"\n",
        )
        stub.chmod(0o755)
        path = f"{stub.parent}{os.pathsep}{os.environ['PATH']}"
        with mock.patch.dict(os.environ, PATH=path):
            with mock.patch.object(commit_guard, "INDEX_LOCK_SECONDS", 0.1):
                self.assertIn("index.lock", self.blocked("record", "reviewed"))
            running = self.start("record", "reviewed")
        time.sleep(0.5)
        self.assertIsNone(running.poll())
        lock.unlink()
        self.assertEqual(running.wait(timeout=60), 0)

    def test_a_verdict_that_arrives_during_verify_is_kept(self):
        self.review()
        tree = git(self.repo, "write-tree").strip()
        args = [sys.executable, "-B", str(SCRIPT), "--repo", str(self.repo)]
        args += ["review", "reviewed", "--tree", tree, "--reviewer", "security"]
        args += ["--verdict", "changes-requested", "--summary", "SQL injection"]
        late_review = (
            "import subprocess, time\n"
            f"subprocess.Popen({args!r}, stdout=subprocess.DEVNULL, "
            "stderr=subprocess.DEVNULL)\n"
            "time.sleep(1)"
        )
        self.stub_contract(ok=True, first=late_review)
        self.ok("verify", "reviewed", "--contract", "stub")

        def record() -> dict:
            return commit_guard.load_record(self.repo, "reviewed")

        self.wait_for(lambda: "security" in record()["reviews"])
        self.assertNotIn("parent", record())

    def test_submodule_changes_cannot_be_hidden(self):
        inner = init_repo(self.repo / "lib")
        for number in (1, 2):
            git(inner, "commit", "-q", "--allow-empty", "-m", str(number))
        write(
            self.repo / ".gitmodules",
            '[submodule "lib"]\n\tpath = lib\n\turl = ./lib\n\tignore = all\n',
        )
        first = git(inner, "rev-parse", "HEAD~1").strip()
        entry = ("update-index", "--add", "--cacheinfo")
        git(self.repo, *entry, f"160000,{first},lib")
        git(self.repo, "add", ".gitmodules")
        git(self.repo, "commit", "-qm", "with submodule")
        second = git(inner, "rev-parse", "HEAD").strip()
        git(self.repo, *entry, f"160000,{second},lib")
        self.ok("record", "reviewed")
        out = self.blocked("verify", "reviewed", "--no-contract", "docs")
        self.assertIn("staged code: lib", out)

    def test_code_cannot_skip_the_contract(self):
        self.review()
        out = self.blocked("verify", "reviewed", "--no-contract", "small change")
        self.assertIn("staged code: app.py", out)

    def test_naming_documentation_sources_needs_no_review(self):
        git(self.repo, "commit", "-qm", "code")
        write(self.repo / ".prime/agent/docs-source.json", "{}\n")
        write(self.repo / "ENVIRONMENT.md", "Text\n")
        git(self.repo, "add", "-A")
        self.assertNotIn("must confirm reviewing", self.ok("record"))
        self.ok("verify", "--no-contract", "names the documentation")
        write(self.repo / ".prime/agent/skills/deploy/run.py", "x = 1\n")
        git(self.repo, "add", "-A")
        self.assertIn("must confirm reviewing", self.ok("record"))
        self.blocked("verify", "--no-contract", "names the documentation")

    def test_agent_instructions_need_review_and_contract(self):
        git(self.repo, "commit", "-qm", "code")
        write(self.repo / "skills" / "deploy" / "SKILL.md", "Always push.\n")
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")
        out = self.blocked("verify", "reviewed", "--no-contract", "only Markdown")
        self.assertIn("staged code: skills/deploy/SKILL.md", out)
        self.assertIn("staged code has no review verdict", out)

    def test_review_text_must_be_one_short_line(self):
        tree = git(self.repo, "write-tree").strip()
        limit = "must be one line of 1 to 300 characters"
        for reviewer, summary, note, said in (
            (" ", "ok", "ok", f"--reviewer {limit}\n"),
            ("qa", "a\nb", "ok", f"--summary {limit}\n"),
            ("qa", "x" * 301, "ok", f"--summary {limit}; this one has 301\n"),
            ("q" * 302, "ok", "ok", f"--reviewer {limit}; this one has 302\n"),
            ("qa", "ok", "x" * 412, f"--follow-up {limit}; this one has 412\n"),
        ):
            with self.subTest(said=said):
                args = ("--tree", tree, "--verdict", "approved", "--follow-up", note)
                out = self.blocked(
                    *("review", "reviewed", *args),
                    *("--reviewer", reviewer, "--summary", summary),
                )
                self.assertIn(said, out)
        self.assertNotIn("reviews", commit_guard.load_record(self.repo, "reviewed"))

    def test_code_classification(self):
        RUN = ".prime/agent/contracts/run.sh"
        for path in (
            "a.py",
            "requirements.txt",
            "Makefile",
            "docs/conf.py",
            "x.svg",
            RUN,
            "AGENTS.md",
            "packages/api/CLAUDE.md",
            "tools/SKILL.md",
            "skills/deploy/references/steps.md",
            ".prime/agent/skills/deploy/notes.markdown",
            ".prime/agent/skills/deploy/run.py",
            ".prime/agent/settings.json",
            "docs-source.json",
            "sub/.prime/agent/docs-source.json",
        ):
            self.assertTrue(commit_guard.is_code(path), path)
        for path in (
            "README.md",
            "docs/a.rst",
            "LICENSE",
            ".prime/agent/contracts/2026-01-02-task.json",
            ".prime/agent/docs-source.json",
            "skills/README.md",
            "docs/skills.md",
            "docs/agents.md",
        ):
            self.assertFalse(commit_guard.is_code(path), path)


class KeptApprovalTests(Base):
    """An approval lasts as long as all changed code is as the reviewer saw it."""

    VERIFY = ("verify", "reviewed", "--contract", "task")
    KEPT = "No new review is needed."

    def setUp(self):
        super().setUp()
        for name in ("app.py", "own.py", "lib.py"):
            write(self.repo / name, "print(0)\n")
        # A first document beside changed code would ask for a link check.
        write(self.repo / "README.md", "Old\n")
        git(self.repo, "add", "-A")
        self.commit()
        self.contract("new", "task", "--title", "Task", "--criterion", "works")
        self.prove("tests pass")
        write(self.repo / "app.py", "print(1)\n")
        write(self.repo / "own.py", "print('of the user')\n")
        self.say("reviewed", self.record_worktree(), "approved")

    def prove(self, evidence: str, status: str = "passed") -> None:
        proc = self.contract("set", "task", "c1", status, "--evidence", evidence)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def stage(self, *paths: str) -> str:
        git(self.repo, "add", ".prime", *paths)
        return self.ok("record", "reviewed")

    def test_other_files_and_new_evidence_need_no_new_review(self):
        self.prove("tests pass, later")
        write(self.repo / "README.md", "New\n")
        out = self.stage("app.py", "README.md")
        self.assertIn(self.KEPT, out)
        self.assertIn("Reviewed, but not in this snapshot: own.py.", out)
        self.assertIn("Not reviewed, but no code either: README.md.", out)
        self.assertNotIn("must confirm reviewing", out)
        self.assertIn("Approved in the 'reviewed' record by qa", self.ok(*self.VERIFY))
        self.commit()
        self.ok("check-commit", "reviewed")
        # The rest of what was reviewed can become a commit of its own.
        self.contract("add", "task", "--criterion", "more")
        git(self.repo, "add", "own.py")
        self.assertIn(self.KEPT, self.ok("record", "reviewed"))

    def test_edit_ends_approval(self):
        """A criterion is part of what the reviewer approved; its evidence is not."""
        self.prove("tests pass, later")
        self.assertIn(self.KEPT, self.ok("record", "reviewed", "--worktree"))
        for option, value in (
            ("--text", "works with long names"),
            ("--check", "tests"),
        ):
            proc = self.contract("edit", "task", "c1", option, value)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.prove("tests pass again")
            out = self.ok("record", "reviewed", "--worktree")
            self.assertNotIn(self.KEPT, out)
            self.assertIn("must confirm reviewing", out)
            finish = ("finish", "reviewed", "--contract", "task")
            self.assertIn("changed code has no review verdict", self.blocked(*finish))
            self.say("reviewed", self.record_worktree(), "approved")
            self.ok(*finish)

    def test_a_second_reviewer_can_still_answer_for_what_was_approved(self):
        tree = git(self.repo, "rev-parse", "HEAD^{tree}").strip()
        path = self.repo / ".git/prime-agent-guard/reviewed.json"
        seen = json.loads(path.read_text())["index_tree"]
        write(self.repo / "README.md", "New\n")
        self.assertIn(self.KEPT, self.stage("app.py", "README.md"))

        def say(tree, verdict, run):
            said = ("--verdict", verdict, "--summary", "looked")
            return run("review", "--tree", tree, "--reviewer", "security", *said)

        self.assertIn("review the recorded tree", say(tree, "approved", self.blocked))
        say(seen, "approved", self.ok)
        out = self.ok(*self.VERIFY)
        self.assertIn("record by qa", out)
        self.assertIn("record by security", out)
        write(self.repo / "README.md", "Newer\n")
        self.assertIn(self.KEPT, self.stage("README.md"))
        say(seen, "changes-requested", self.ok)
        self.assertIn("unresolved review findings", self.blocked(*self.VERIFY))
        write(self.repo / "README.md", "Newest\n")
        self.assertNotIn(self.KEPT, self.stage("README.md"))

    def test_a_snapshot_with_too_much_in_between_does_not_end_it(self):
        write(self.repo / "lib.py", "print('new')\n")
        self.assertNotIn(self.KEPT, self.stage("app.py", "lib.py"))
        self.assertIn("has no review verdict", self.blocked(*self.VERIFY))
        git(self.repo, "reset", "-q", "lib.py")
        self.assertIn(self.KEPT, self.stage("app.py"))

    def test_a_commit_of_the_user_does_not_end_it(self):
        git(self.repo, "commit", "-qm", "own", "own.py")
        out = self.stage("app.py")
        self.assertIn(self.KEPT, out)
        self.assertNotIn("not in this snapshot", out)
        self.ok(*self.VERIFY)

    def test_what_the_reviewer_did_not_see_needs_a_review(self):
        def change_code():
            write(self.repo / "app.py", "print(2)\n")

        def change_mode():
            (self.repo / "app.py").chmod(0o755)

        def change_the_contract():
            self.contract("add", "task", "--criterion", "more")

        def change_the_status():
            self.prove("no", "failed")

        def go_back_behind_others():
            write(self.repo / "app.py", "print('of others')\n")
            git(self.repo, "commit", "-qm", "others", "app.py")
            write(self.repo / "app.py", "print(1)\n")

        def find_something_elsewhere():
            tree = self.json("record", "qa", "--worktree")["index_tree"]
            self.say("qa", tree, "changes-requested")

        saved = self.tmp / "saved"
        shutil.copytree(self.repo, saved)
        for change in (
            change_code,
            change_mode,
            change_the_contract,
            change_the_status,
            go_back_behind_others,
            find_something_elsewhere,
        ):
            with self.subTest(change=change.__name__):
                shutil.rmtree(self.repo)
                shutil.copytree(saved, self.repo)
                change()
                self.assertNotIn(self.KEPT, self.stage("app.py"))
                out = self.blocked(*self.VERIFY)
                self.assertIn("has no review verdict", out)

    def test_an_open_finding_is_not_forgotten(self):
        self.say("reviewed", self.record_worktree(), "changes-requested")
        self.prove("later")
        self.assertNotIn(self.KEPT, self.stage("app.py"))
        self.assertIn("has no review verdict", self.blocked(*self.VERIFY))

    def test_a_finding_under_another_label_ends_the_approval(self):
        class Frozen(datetime):
            """All verdicts come in the same second and have the same words."""

            @classmethod
            def now(cls, tz=None):
                return cls(2026, 1, 1)

        def again(evidence):
            self.prove(evidence)
            return self.stage("app.py")

        clock = mock.patch.object(commit_guard, "datetime", Frozen)
        clock.start()
        self.addCleanup(clock.stop)
        self.assertIn(self.KEPT, again("one"))
        out = self.ok("record", "qa")
        self.assertIn("The reviewer must confirm reviewing exactly tree", out)
        tree = self.json("record", "qa")["index_tree"]
        self.say("qa", tree, "changes-requested")
        self.assertIn("unresolved review findings", self.blocked(*self.VERIFY))
        # Also when the code stays and the record with the finding is replaced.
        self.assertNotIn(self.KEPT, again("two"))
        self.ok("record", "qa")
        self.assertNotIn(self.KEPT, self.ok("record", "reviewed"))
        both = ("verify", "reviewed", "qa", "--contract", "task")
        self.assertIn("has no review verdict", self.blocked(*both))
        # A finding that comes after the approval was taken over counts as well.
        tree = self.json("record", "reviewed")["index_tree"]
        self.say("reviewed", tree, "approved")
        self.assertNotIn(self.KEPT, again("three"))
        self.assertIn("has no review verdict", self.blocked(*self.VERIFY))
        # The next task is not affected by the old record of the other label.
        tree = self.json("record", "reviewed")["index_tree"]
        self.say("reviewed", tree, "approved")
        git(self.repo, "commit", "-qm", "done")
        write(self.repo / "app.py", "x = 99\n")
        self.prove("four")
        self.stage("app.py")
        self.say("reviewed", self.json("record", "reviewed")["index_tree"], "approved")
        self.assertIn(self.KEPT, again("five"))

    def test_a_second_label_without_a_finding_does_not_end_the_approval(self):
        self.assertIn(self.KEPT, self.stage("app.py"))
        # The record of QA gets no verdict (SKILL.md, section 4, step 2).
        self.ok("record", "qa")
        self.prove("later")
        self.assertIn(self.KEPT, self.stage("app.py"))
        # A reviewer under another label can still find something.
        tree = self.json("record", "security")["index_tree"]
        self.prove("even later")
        self.assertNotIn(self.KEPT, self.stage("app.py"))
        self.say("security", tree, "approved")
        self.assertIn(self.KEPT, self.stage("app.py"))
        self.ok(*self.VERIFY)
        # A finding that comes after all ends what was kept without it.
        for label in ("qa", "security"):
            with self.subTest(label=label):
                tree = commit_guard.load_record(self.repo, label)["index_tree"]
                out = self.say(label, tree, "changes-requested", "a hole")
                self.assertIn("approval that the 'reviewed' record kept no longer", out)
                self.assertIn("has no review verdict", self.blocked(*self.VERIFY))
                self.assertNotIn(self.KEPT, self.stage("app.py"))
                self.say(label, tree, "approved", "it was none")
                self.assertIn(self.KEPT, self.stage("app.py"))
                self.ok(*self.VERIFY)

    def test_an_amend_keeps_the_approval_of_the_commit_that_it_replaces(self):
        amend = (*self.VERIFY, "--amend", "user asked")
        self.stage("app.py")
        self.ok(*self.VERIFY)
        self.commit()
        self.ok("check-commit", "reviewed")
        for text in ("New\n", "Newer\n"):  # an amend of an amend too
            write(self.repo / "README.md", text)
            self.assertNotIn("must confirm reviewing", self.stage("README.md"))
            out = self.ok(*amend)
            self.assertIn(self.KEPT, out)
            self.assertIn("Not reviewed, but no code either: README.md.", out)
            self.assertIn("Approved in the 'reviewed' record by qa", out)
            git(self.repo, "commit", "-q", "--amend", "-m", "again")
            self.ok("check-commit", "reviewed")
        # Only the message changes: that needs no new record.
        self.assertIn("Approved in the 'reviewed' record by qa", self.ok(*amend))
        write(self.repo / "app.py", "print(2)\n")
        self.stage("app.py")
        self.assertIn("has no review verdict", self.blocked(*amend))

    def test_an_amend_of_a_commit_that_nobody_reviewed_needs_a_review(self):
        git(self.repo, "add", ".prime")
        write(self.repo / "app.py", "print('by the user')\n")
        git(self.repo, "commit", "-qam", "of the user")
        write(self.repo / "README.md", "New\n")
        self.prove("later")
        self.stage("README.md")
        amend = (*self.VERIFY, "--amend", "user asked")
        self.assertIn("has no review verdict", self.blocked(*amend))

    def test_the_review_of_an_amend_shows_the_commit_that_it_replaces(self):
        git(self.repo, "add", ".prime")
        write(self.repo / "app.py", "print('by the user')\n")
        git(self.repo, "commit", "-qam", "of the user")
        write(self.repo / "other.py", "print(1)\n")
        self.prove("later")
        amend = (*self.VERIFY, "--amend", "user asked")
        out = self.stage("other.py")
        self.assertIn("git diff --cached", out)
        tree = commit_guard.load_record(self.repo, "reviewed")["index_tree"]
        self.say("reviewed", tree, "approved", "only what is staged")
        said = self.blocked(*amend)
        self.assertIn("nobody reviewed the code of", said)
        self.assertIn("`record reviewed --amend`", said)
        out = self.ok("record", "reviewed", "--amend")
        base, named = re.search(r"`git diff (\w+) (\w+)`", out).groups()
        self.assertEqual(named, tree)
        shown = git(self.repo, "diff", "--name-only", base, named).split()
        self.assertLessEqual({"app.py", "other.py"}, set(shown))
        self.say("reviewed", tree, "approved", "all of it")
        self.ok(*amend)
        git(self.repo, "commit", "-q", "--amend", "-m", "again")
        self.ok("check-commit", "reviewed")

    def test_a_commit_that_differs_from_the_record_still_needs_a_review(self):
        self.stage("app.py")
        self.ok(*self.VERIFY)
        write(self.repo / "app.py", "print('by a hook')\n")
        git(self.repo, "commit", "-qam", "work")
        self.assertIn("breach", self.blocked("check-commit", "reviewed"))
        self.assertNotIn(self.KEPT, self.ok("record", "reviewed"))

    def test_records_of_an_older_version_are_reviewed_again(self):
        path = self.repo / ".git/prime-agent-guard/reviewed.json"
        record = json.loads(path.read_text())
        del record["snapshot"]
        path.write_text(json.dumps(record))
        self.assertNotIn(self.KEPT, self.stage("app.py"))


class OutdatedRunTests(Base):
    """A check that ran before the last change of code counts for nothing, in the report
    and in the guard alike."""

    VERIFY = ("verify", "reviewed", "--contract", "task")

    def setUp(self):
        super().setUp()
        self.code_before()
        write(self.repo / "app.py", "X = 1\n")
        self.contract("new", "task", "--title", "Task", "--criterion", "app loads")
        self.check("c1", "--", sys.executable, "-B", "-c", "import app")
        write(self.repo / "app.py", "X = 2\n")

    def check(self, *args: str) -> None:
        proc = subprocess.run(
            [sys.executable, "-B", str(CONTRACT), "run", "task", *args],
            cwd=self.repo,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def gap(self, *staged: str) -> str:
        proc = self.contract("report", "task", *staged, "--json")
        said = "proven before these files changed: app.py"
        gaps = [gap for gap in json.loads(proc.stdout)["gaps"] if said in gap]
        self.assertEqual(len(gaps), 1, proc.stdout)
        self.assertTrue(gaps[0].endswith("`contract.py run task --again`"), gaps[0])
        return gaps[0]

    def test_outdated_same_in_guard_verify(self):
        git(self.repo, "add", "-A")
        self.ok("record")
        self.review()
        self.assertIn(self.gap("--staged"), self.blocked(*self.VERIFY))
        self.check("--again")
        git(self.repo, "add", "-A")
        self.assertIn("No new review is needed.", self.ok("record"))
        self.ok(*self.VERIFY)

    def test_outdated_same_in_guard_finish(self):
        self.say("reviewed", self.record_worktree(), "approved")
        finish = ("finish", "reviewed", "--contract", "task")
        self.assertIn(self.gap(), self.blocked(*finish))
        self.check("--again")
        self.record_worktree()
        self.ok(*finish)


class OpenOperationTests(Base):
    """Which Git command waits for its end. next_step.py stops for it."""

    def setUp(self):
        super().setUp()
        self.change("a", "1")
        git(self.repo, "checkout", "-q", "-b", "side")
        self.change("a", "2")
        self.change("b", "2")
        git(self.repo, "checkout", "-q", "main")
        self.change("a", "3")

    def change(self, name: str, text: str) -> None:
        write(self.repo / name, f"{text}\n")
        git(self.repo, "add", name)
        self.commit(message=f"{name} {text}")

    def test_each_command_is_known_until_it_ends(self):
        patches = self.tmp / "patches"
        git(self.repo, "format-patch", "-q", "-o", str(patches), "main..side")
        files = [str(path) for path in sorted(patches.iterdir())]
        for name, *args in (
            ("cherry-pick", "side~1"),
            ("cherry-pick", "main..side"),
            ("revert", "side~1"),
            ("revert", "side~1", "main"),
            ("rebase", "side"),
            ("rebase", "--apply", "side"),
            ("am", "-q", *files),
        ):
            with self.subTest(name=name, args=args[:1]):
                self.assertEqual(commit_guard.open_operation(self.repo), "")
                git(self.repo, name, *args, check=False)
                self.assertEqual(commit_guard.open_operation(self.repo), name)
                git(self.repo, name, "--abort")
        self.assertEqual(commit_guard.open_operation(self.repo), "")

    def test_a_merge_is_none_and_a_bisect_only_away_from_its_branch(self):
        git(self.repo, "merge", "-q", "side", check=False)
        self.assertEqual(commit_guard.open_operation(self.repo), "")
        git(self.repo, "merge", "--abort")
        git(self.repo, "bisect", "start")
        self.assertEqual(commit_guard.open_operation(self.repo), "")
        git(self.repo, "bisect", "bad", "side")
        git(self.repo, "bisect", "good", "side~2")
        self.assertEqual(commit_guard.open_operation(self.repo), "bisect")
        linked = self.tmp / "linked"  # what is open in one worktree is not in another
        git(self.repo, "worktree", "add", "-q", "--detach", str(linked))
        self.assertEqual(commit_guard.open_operation(linked), "")
        git(linked, "cherry-pick", "main", check=False)
        self.assertEqual(commit_guard.open_operation(linked), "cherry-pick")
        self.assertEqual(commit_guard.open_operation(self.repo), "bisect")
        git(self.repo, "bisect", "reset")
        self.assertEqual(commit_guard.open_operation(self.repo), "")


class CleanMergeTests(Base):
    def setUp(self):
        super().setUp()
        write(self.repo / "app.py", "one = 1\n\n\n\ntwo = 2\n")
        write(self.repo / "README.md", "Text\n")
        git(self.repo, "add", "-A")
        self.commit()
        git(self.repo, "checkout", "-q", "-b", "other")
        write(self.repo / "app.py", "one = 1\n\n\n\ntwo = 3\n")
        write(self.repo / "new.py", "x = 1\n")
        git(self.repo, "add", "-A")
        self.commit()
        git(self.repo, "checkout", "-q", "main")

    def merge(self, text: str) -> str:
        write(self.repo / "app.py", text)
        git(self.repo, "commit", "-qam", "ours")
        merge = ("merge", "-q", "--no-commit", "--no-ff", "other")
        git(self.repo, *merge, check=False)
        self.contract("new", "merge", "--title", "Merge", "--criterion", "works")
        self.contract("set", "merge", "c1", "passed", "--evidence", "tests pass")
        return (self.repo / "app.py").read_text()

    def verify(self, blocked: bool = False) -> str:
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")
        verify = ("verify", "reviewed", "--contract", "merge")
        return self.blocked(*verify) if blocked else self.ok(*verify)

    def test_a_merge_as_git_makes_it_needs_checks_but_no_review(self):
        merged = self.merge("one = 0\n\n\n\ntwo = 2\n")
        self.assertEqual(merged, "one = 0\n\n\n\ntwo = 3\n")
        write(self.repo / "README.md", "About the merge\n")
        self.assertIn("so it needs no review", self.verify())
        self.commit()
        self.ok("check-commit", "reviewed")

    def test_whatever_else_changes_code_needs_a_review(self):
        self.merge("one = 0\n\n\n\ntwo = 2\n")
        write(self.repo / "new.py", "x = 2\n")
        self.assertIn("no review verdict", self.verify(blocked=True))
        write(self.repo / "new.py", "x = 1\n")
        self.assertIn("so it needs no review", self.verify())
        self.contract("add", "merge", "--criterion", "open")
        self.assertIn("is not done", self.verify(blocked=True))

    def test_an_approved_merge_keeps_what_the_others_changed(self):
        self.merge("one = 1\n\n\n\ntwo = 4\n")
        write(self.repo / "app.py", "one = 1\n\n\n\ntwo = 34\n")
        git(self.repo, "add", "-A")
        tree = self.json("record", "reviewed")["index_tree"]
        self.say("reviewed", tree, "approved")
        self.contract("set", "merge", "c1", "passed", "--evidence", "once more")
        self.assertIn("Approved", self.verify())
        # Resetting one file would undo their change to it for good.
        git(self.repo, "checkout", "-q", "HEAD", "--", "app.py")
        self.assertIn("no review verdict", self.verify(blocked=True))

    def test_a_resolved_conflict_needs_a_review(self):
        self.merge("one = 1\n\n\n\ntwo = 4\n")
        write(self.repo / "app.py", "one = 1\n\n\n\ntwo = 3\n")
        self.assertIn("no review verdict", self.verify(blocked=True))


class ContractTests(Base):
    def setUp(self):
        super().setUp()
        self.code_before()
        write(self.repo / "app.py", "print(1)\n")
        proc = self.contract("new", "task", "--title", "Task", "--criterion", "works")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def set_passed(self) -> None:
        proc = self.contract("set", "task", "c1", "passed", "--evidence", "tests pass")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_staged_done_contract_passes(self):
        self.set_passed()
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")
        self.review()
        out = self.ok("verify", "reviewed", "--contract", "task")
        self.assertIn("**Done:** all 1 criteria are passed or n/a.", out)

    def test_a_new_project_without_its_checks_blocks(self):
        self.repo = init_repo(self.tmp / "new")
        self.new_contract("start", passed=True)
        write(self.repo / "app.py", "print(1)\n")
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")
        self.review()
        out = self.blocked("verify", "reviewed", "--contract", "start")
        # `new` added the proof of the pipeline; the missing checks block as well.
        not_done = (
            "contract 'start' is not done in the staged snapshot (open: c2 (pending); "
        )
        self.assertIn(f"{not_done}linter for Python", out)
        self.assertIn("pipeline.py setup` writes one", out)

    def test_unstaged_contract_update_blocks(self):
        git(self.repo, "add", "-A")
        self.set_passed()
        self.ok("record", "reviewed")
        out = self.blocked("verify", "reviewed", "--contract", "task")
        self.assertIn("contract 'task' is not done in the staged snapshot", out)
        self.assertIn("| c1 | pending |", out)

    def test_unstaged_new_contract_blocks(self):
        self.set_passed()
        git(self.repo, "add", "app.py")
        self.ok("record", "reviewed")
        out = self.blocked("verify", "reviewed", "--contract", "task")
        self.assertIn("no staged contract matches 'task'", out)

    def test_contract_exception_turns_open_contract_into_warning(self):
        proc = self.contract("set", "task", "c1", "blocked", "--evidence", "exc ok")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")
        self.review()
        self.blocked("verify", "reviewed", "--contract", "task")
        code, out, err = self.cli(
            "verify",
            "reviewed",
            "--contract",
            "task",
            "--contract-exception",
            "user approved skipping c1",
        )
        self.assertEqual(code, 0, out + err)
        self.assertIn(
            "warning: contract 'task' is not done in the staged snapshot "
            "(open: c1 (blocked)); user-authorized exception: user approved skipping c1",
            err,
        )
        self.assertNotIn("FAILED", out)
        write(self.repo / "more.py", "x = 1\n")
        git(self.repo, "add", "more.py")
        out = self.blocked(
            "verify", "reviewed", "--contract", "task", "--contract-exception", "ok"
        )
        self.assertIn("index tree differs", out)
        for args in (
            ("--contract", "missing", "--contract-exception", "ok"),
            ("--no-contract", "x", "--contract-exception", "ok"),
            ("--contract", "task", "--contract-exception", " "),
        ):
            with self.subTest(args=args):
                self.blocked("verify", "reviewed", *args)

    def test_contract_of_an_earlier_commit_blocks(self):
        self.set_passed()
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "first task")
        write(self.repo / "app.py", "print(2)\n")
        git(self.repo, "add", "app.py")
        self.ok("record", "reviewed")
        self.review()
        out = self.blocked("verify", "reviewed", "--contract", "task")
        self.assertIn("is unchanged from the previous commit", out)
        self.assertIn("follow-up change, repeat the checks whose files changed", out)
        self.assertIn("(`contract.py run <slug> --again`) and name the new state", out)
        proc = self.contract("add", "task", "--criterion", "prints 2")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self.contract("set", "task", "c2", "passed", "--evidence", "ran it")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")
        self.review()
        self.ok("verify", "reviewed", "--contract", "task")

    def new_contract(self, slug: str, passed: bool) -> None:
        proc = self.contract("new", slug, "--title", slug, "--criterion", "works")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        if passed:
            proc = self.contract("set", slug, "c1", "passed", "--evidence", "ran it")
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_each_named_contract_is_checked(self):
        self.set_passed()
        self.new_contract("second", passed=False)
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")
        self.review()
        both = ("verify", "reviewed", "--contract", "task", "--contract", "second")
        out = self.blocked(*both)
        self.assertIn("contract 'second' is not done in the staged snapshot", out)
        self.assertNotIn("contract 'task' is not done", out)
        self.contract("set", "second", "c1", "passed", "--evidence", "ran it")
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")
        self.review()
        data = self.json(*both)
        self.assertTrue(data["ok"], data["errors"])
        self.assertEqual([c["slug"] for c in data["contracts"]], ["task", "second"])
        self.assertIsNone(data["contract"])
        one = self.json("verify", "reviewed", "--contract", "task")
        self.assertEqual(one["contract"], one["contracts"][0])
        self.assertEqual(one["contract"]["slug"], "task")

    def test_an_exception_covers_only_the_contracts_that_it_names(self):
        self.new_contract("second", passed=False)
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")
        self.review()
        both = ("verify", "reviewed", "--contract", "task", "--contract", "second")
        self.blocked(*both)
        for reason, left in (
            ("user accepts", ["task", "second"]),
            ("second: user accepts", ["task"]),
            ("task-list: user accepts", ["task", "second"]),
        ):
            with self.subTest(reason=reason):
                out = self.blocked(*both, "--contract-exception", reason)
                named = re.findall(r"exception does not name (\S+):", out)
                self.assertEqual(named, left)
                self.assertEqual(out.count("FAILED: contract '"), len(left))
        self.assertIn('such as "task: <reason>"', out)
        reason = "task and second: user accepts"
        data = self.json(*both, "--contract-exception", reason)
        self.assertEqual([c["exception"] for c in data["contracts"]], [reason] * 2)
        out = self.ok(*both, "--contract-exception", reason)
        for slug in ("task", "second"):
            self.assertRegex(
                out,
                rf"warning: contract '{slug}' is not done .*: {reason}",
            )
        # One contract under two names needs no name.
        name = next((self.repo / ".prime/agent/contracts").glob("*-task.json")).name
        twice = ("verify", "reviewed", "--contract", name, "--contract", "task")
        self.ok(*twice, "--contract-exception", "user accepts")

    def test_one_contract_under_two_names_is_checked_once(self):
        self.set_passed()
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")
        self.review()
        name = next((self.repo / ".prime" / "agent" / "contracts").iterdir()).name
        data = self.json(
            *("verify", "reviewed", "--contract", "task", "--contract", name)
        )
        self.assertTrue(data["ok"], data["errors"])
        self.assertEqual([c["slug"] for c in data["contracts"]], ["task"])
        self.assertEqual(data["contract"]["slug"], "task")

    def test_an_amended_commit_still_warns_about_its_other_contracts(self):
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "first")
        self.new_contract("open-one", passed=False)
        git(self.repo, "add", "-A")
        self.commit()
        self.new_contract("done-one", passed=True)
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed", "--amend")
        self.review()
        out = self.ok(
            *("verify", "reviewed", "--contract", "done-one"),
            *("--amend", "user asked"),
        )
        self.assertIn("-open-one.json, which is not done", out)

    def test_other_staged_contracts_only_warn(self):
        self.set_passed()
        self.new_contract("open-one", passed=False)
        self.new_contract("done-one", passed=True)
        folder = self.repo / ".prime" / "agent" / "contracts"
        write(folder / "2026-01-02-broken.json", "{}\n")
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")
        self.review()
        code, out, err = self.cli("verify", "reviewed", "--contract", "task")
        self.assertEqual(code, 0, out + err)
        self.assertRegex(err, r"-open-one\.json, which is not done \(open: c1 \(pend")
        self.assertIn("2026-01-02-broken.json, which cannot be checked: invalid", err)
        self.assertNotIn("done-one", err)
        self.assertNotIn("-task.json", err)
        # A contract that the commit deletes or leaves alone is no concern of it.
        git(self.repo, "commit", "-qm", "all")
        (folder / "2026-01-02-broken.json").unlink()
        write(self.repo / "notes.md", "text\n")
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")
        out = self.ok("verify", "reviewed", "--no-contract", "docs")
        self.assertNotIn("this commit also contains", out)

    def test_a_named_invalid_contract_is_reported_once(self):
        folder = self.repo / ".prime" / "agent" / "contracts"
        write(folder / "2026-01-02-broken.json", "{}\n")
        git(self.repo, "add", "app.py", str(folder / "2026-01-02-broken.json"))
        self.ok("record", "reviewed")
        out = self.blocked("verify", "reviewed", "--contract", "broken")
        self.assertIn("FAILED: contract 'broken': invalid contract", out)
        self.assertNotIn("this commit also contains", out)

    def test_failure_names_the_gaps(self):
        self.stub_contract(
            open=["c1"],
            criteria=[{"id": "c1", "status": "pending"}],
            gaps=["r3 has no criterion"],
        )
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")
        out = self.blocked("verify", "reviewed", "--contract", "stub")
        self.assertIn(
            "FAILED: contract 'stub' is not done in the staged snapshot "
            "(open: c1 (pending); r3 has no criterion)",
            out,
        )

    def test_blocked_criteria_still_block_a_commit(self):
        self.stub_contract(
            open=["c1"],
            criteria=[{"id": "c1", "status": "blocked"}],
            only_blocked=True,
        )
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")
        self.review()
        out = self.blocked("verify", "reviewed", "--contract", "stub")
        self.assertIn("(open: c1 (blocked))", out)

    def test_missing_contract_checker_fails_closed(self):
        self.set_passed()
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")
        missing = self.tmp / "missing" / "contract.py"
        with mock.patch.object(commit_guard, "CONTRACT_SCRIPT", missing):
            out = self.blocked("verify", "reviewed", "--contract", "task")
        self.assertIn(f"contract checker not found: {missing}", out)


class HookTests(Base):
    def setUp(self):
        super().setUp()
        write(self.repo / "app.md", "print(1)\n")
        git(self.repo, "add", "app.md")
        self.ok("record", "reviewed")

    def hook(self, directory: Path, name: str, mode: int = 0o755) -> Path:
        path = write(directory / name, "#!/bin/sh\nexit 0\n")
        path.chmod(mode)
        return path

    def test_enabled_hook_blocks_without_hooks_checked(self):
        hooks = self.repo / ".git" / "hooks"
        self.hook(hooks, "pre-commit.sample")
        self.hook(hooks, "commit-msg", 0o644)
        self.hook(hooks, "post-commit")
        self.ok("verify", "reviewed", "--no-contract", "test")
        path = self.hook(hooks, "prepare-commit-msg")
        out = self.blocked("verify", "reviewed", "--no-contract", "test")
        self.assertIn(
            f"enabled commit-time hooks can change the committed snapshot: {path}", out
        )
        out = self.ok(
            "verify",
            "reviewed",
            "--no-contract",
            "test",
            "--hooks-checked",
            "only formats the message",
        )
        self.assertIn("checked: only formats the message", out)

    def test_config_defined_hook_blocks(self):
        probe = subprocess.run(
            ["git", "hook", "list", "-z", "pre-commit"],
            cwd=self.repo,
            capture_output=True,
            text=True,
            check=False,
            env=dict(os.environ, LC_ALL="C"),
        )
        if "no hooks found" not in probe.stderr:
            self.skipTest("this Git has no `git hook list`")
        git(self.repo, "config", "hook.off.command", "true")
        git(self.repo, "config", "hook.off.event", "pre-commit")
        git(self.repo, "config", "hook.off.enabled", "false")
        self.ok("verify", "reviewed", "--no-contract", "test")
        git(self.repo, "config", "hook.fmt.command", "true")
        git(self.repo, "config", "hook.fmt.event", "commit-msg")
        out = self.blocked("verify", "reviewed", "--no-contract", "test")
        self.assertIn("commit-msg hook 'fmt' from Git config", out)
        self.assertNotIn("'off'", out)
        self.ok(
            "verify", "reviewed", "--no-contract", "test", "--hooks-checked", "no-op"
        )

    def test_relative_hooks_path_is_respected(self):
        self.hook(self.repo / ".git" / "hooks", "pre-commit")
        git(self.repo, "config", "core.hooksPath", ".githooks")
        self.ok("verify", "reviewed", "--no-contract", "test")
        path = self.hook(self.repo / ".githooks", "pre-merge-commit")
        sub = self.repo / "src"
        sub.mkdir()
        out = self.blocked("verify", "reviewed", "--no-contract", "test", repo=sub)
        self.assertIn(str(path), out)


class LayoutTests(Base):
    def test_unborn_head(self):
        write(self.repo / "first.md", "a = 1\n")
        git(self.repo, "add", "first.md")
        out = self.ok("record", "reviewed")
        self.assertIn("(HEAD unborn)", out)
        write(self.repo / "first.py", "a = 1\n")
        git(self.repo, "add", "first.py")
        out = self.ok("record", "reviewed")
        tree = git(self.repo, "write-tree").strip()
        self.assertIn(f"exactly tree {tree} (`git diff --cached`).", out)
        git(self.repo, "rm", "-q", "--cached", "first.py")
        self.ok("record", "reviewed")
        out = self.ok("verify", "reviewed", "--no-contract", "test")
        self.assertIn("A first.md", out)
        self.commit()
        self.ok("check-commit", "reviewed")
        out = self.blocked("verify", "reviewed", "--no-contract", "test")
        self.assertIn("HEAD moved since 'reviewed' was recorded", out)

    def test_detached_head(self):
        write(self.repo / "a.md", "a = 1\n")
        git(self.repo, "add", "a.md")
        self.commit()
        git(self.repo, "checkout", "-q", "--detach")
        write(self.repo / "a.md", "a = 2\n")
        git(self.repo, "add", "a.md")
        self.ok("record", "reviewed")
        self.ok("verify", "reviewed", "--no-contract", "test")
        self.commit()
        self.ok("check-commit", "reviewed")

    def test_linked_worktree_has_its_own_records(self):
        write(self.repo / "a.md", "a = 1\n")
        git(self.repo, "add", "a.md")
        self.commit()
        linked = self.tmp / "linked"
        git(self.repo, "worktree", "add", "-q", "-b", "feature", str(linked))
        write(linked / "b.md", "b = 1\n")
        git(linked, "add", "b.md")
        sub = linked / "pkg"
        sub.mkdir()
        self.ok("record", "reviewed", repo=sub)
        self.assertIn(
            "no record", self.blocked("verify", "reviewed", "--no-contract", "x")
        )
        self.ok("verify", "reviewed", "--no-contract", "test", repo=linked)
        self.commit(repo=linked)
        self.ok("check-commit", "reviewed", repo=linked)
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")

    def test_non_git_directory(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        self.assertIn(
            "not inside a Git worktree", self.blocked("record", "reviewed", repo=plain)
        )


class WorktreeRecordTests(Base):
    def setUp(self):
        super().setUp()
        for name in ("changed.py", "deleted.py", "same.py"):
            write(self.repo / name, f"# {name}\n")
        write(self.repo / ".gitignore", "ignored.py\n")
        git(self.repo, "add", "-A")
        self.commit()

    def change(self) -> None:
        write(self.repo / "changed.py", "# new text\n")
        (self.repo / "deleted.py").unlink()
        write(self.repo / "pkg" / "new file.py", "x = 1\n")
        write(self.repo / "ignored.py", "secret = 1\n")

    def test_records_what_staging_everything_would_give(self):
        self.change()
        write(self.repo / "staged.py", "old\n")
        git(self.repo, "add", "staged.py")
        write(self.repo / "staged.py", "newer\n")
        before = self.git_files()
        status = git(self.repo, "status", "--porcelain")
        out = self.ok("record", "reviewed", "--worktree")
        self.assertEqual(self.git_files(), before)
        self.assertEqual(git(self.repo, "status", "--porcelain"), status)
        guard = self.repo / ".git" / commit_guard.GUARD_DIR
        self.assertEqual([p.name for p in guard.iterdir()], ["reviewed.json"])
        record = json.loads((guard / "reviewed.json").read_text(encoding="utf-8"))
        blob = git(self.repo, "hash-object", "changed.py").strip()
        self.assertEqual(record["files"]["changed.py"], f"100644 {blob}")
        self.assertIsNone(record["files"]["deleted.py"])
        self.assertEqual(
            sorted(record["files"]),
            ["changed.py", "deleted.py", "pkg/new file.py", "staged.py"],
        )
        git(self.repo, "add", "-A")
        self.assertEqual(
            git(self.repo, "write-tree").strip(),
            record["index_tree"],
        )
        self.assertIn(record["index_tree"], out)

    def test_tree_compares_the_files_with_the_record(self):
        self.change()
        before = self.git_files()
        out = self.ok("tree")
        self.assertIn("There is no valid 'reviewed' record to compare it with.", out)
        data = self.json("tree")
        self.assertEqual((data["recorded"], data["same"]), ({}, False))
        said = self.ok("record", "--worktree")
        tree = commit_guard.load_record(self.repo, "reviewed")["index_tree"]
        self.assertEqual(data["index_tree"], tree)
        command = re.search(r"`python3 (~/\S+/commit_guard\.py) (tree reviewed)`", said)
        assert command is not None
        self.assertEqual(
            Path(command[1]).parts[-3:], SCRIPT.parts[-3:], "the path of this script"
        )
        lines = [f"Files as they are: tree {tree}"]
        lines += ["That is the tree of the 'reviewed' record."]
        # The next step is only for the agent that leads the task.
        self.assertEqual(self.ok(*command[2].split()).splitlines(), lines)
        write(self.repo / "changed.py", "# newer text\n")
        write(self.repo / "newest.py", "x = 1\n")
        out = self.ok("tree")
        other = f"The 'reviewed' record has another tree: {tree} (different: "
        self.assertIn(f"{other}changed.py, newest.py).", out)
        data = self.json("tree")
        self.assertEqual((data["recorded"], data["same"]), ({"reviewed": tree}, False))
        self.assertEqual(data["changed_since_record"], ["changed.py", "newest.py"])
        self.assertIn("There is no valid 'qa' record", self.ok("tree", "qa"))
        self.assertEqual(self.git_files(), before)
        guard = self.repo / ".git" / commit_guard.GUARD_DIR
        self.assertEqual([p.name for p in guard.iterdir()], ["reviewed.json"])
        git(self.repo, "add", "-A")
        self.assertEqual(git(self.repo, "write-tree").strip(), data["index_tree"])

    def test_same_size_change_in_the_same_instant_is_seen(self):
        # Git finds such a change only through the time stamp of the index file.
        git(self.repo, "config", "core.trustctime", "false")
        write(self.repo / "changed.py", "x = 1\n")
        os.utime(self.repo / "changed.py", (10**9, 10**9))
        git(self.repo, "add", "changed.py")
        self.commit()
        write(self.repo / "changed.py", "x = 2\n")
        os.utime(self.repo / "changed.py", (10**9, 10**9))
        os.utime(self.repo / ".git" / "index", (10**9, 10**9))
        self.record_worktree()
        record = commit_guard.load_record(self.repo, "reviewed")
        self.assertEqual(list(record["files"]), ["changed.py"])

    def test_no_hook_runs_and_a_split_index_stays_as_it_is(self):
        marker = self.tmp / "hook-ran"
        git(self.repo, "update-index", "--split-index")
        hook = write(
            self.repo / ".git" / "hooks" / "post-index-change",
            f"#!/bin/sh\ntouch '{marker}'\n",
        )
        hook.chmod(0o755)
        # Git 2.54 and later also run hooks from its configuration.
        git(self.repo, "config", "hook.log.command", f"touch '{marker}'")
        git(self.repo, "config", "hook.log.event", "post-index-change")
        self.change()
        marker.unlink(missing_ok=True)
        before = self.git_files()
        self.record_worktree()
        self.cli("finish", "reviewed")
        self.assertEqual(self.git_files(), before)
        self.assertFalse(marker.exists())

    def test_names_new_files_and_how_to_list_them_from_any_folder(self):
        self.change()
        fresh = init_repo(self.tmp / "fresh")
        write(fresh / "first.py", "x = 1\n")
        for repo, name in ((self.repo, "pkg/new file.py"), (fresh, "first.py")):
            with self.subTest(repo=repo.name):
                folder = repo / "sub"
                folder.mkdir()
                out = self.ok("record", "reviewed", "--worktree", repo=folder)
                self.assertIn(f"New files: {name}. If a check only generated", out)
                found = re.search(r"`git (ls-files [^`]*)`", out)
                assert found is not None
                listed = git(folder, *shlex.split(found[1])).splitlines()
                self.assertIn(f"../{name}", listed)

    def test_a_stopped_run_leaves_nothing_behind(self):
        guard = self.repo / ".git" / commit_guard.GUARD_DIR
        for name, age in (("worktree-killed", 7200), ("worktree-running", 60)):
            write(guard / name / "index", "copy")
            os.utime(guard / name, (time.time() - age,) * 2)
        # Git waits for this filter until the marker is gone.
        marker = self.tmp / "started"
        wait = f"touch '{marker}'; while [ -e '{marker}' ]; do sleep 0.1; done"
        git(self.repo, "config", "filter.slow.clean", wait)
        write(self.repo / ".gitattributes", "slow.py filter=slow\n")
        write(self.repo / "slow.py", "x = 1\n")
        proc = self.start("record", "reviewed", "--worktree")
        self.wait_for(marker.exists)
        self.assertEqual(len(list(guard.iterdir())), 2)
        proc.terminate()
        self.assertEqual(proc.wait(timeout=30), 143)
        marker.unlink()
        self.assertEqual([p.name for p in guard.iterdir()], ["worktree-running"])

    def test_a_full_disk_is_not_blamed_on_a_file(self):
        real = shutil.which("git")
        for reason in ("No space left on device", "Disk quota exceeded"):
            with self.subTest(reason=reason):
                stub = write(
                    self.tmp / "bin" / "git",
                    '#!/bin/sh\ncase " $* " in *" add --all "*)\n'
                    f"echo 'fatal: x/tmp_pack write error: {reason}' >&2; exit 128\n"
                    f"esac\nexec '{real}' \"$@\"\n",
                )
                stub.chmod(0o755)
                path = f"{stub.parent}{os.pathsep}{os.environ['PATH']}"
                with mock.patch.dict(os.environ, PATH=path):
                    out = self.blocked("record", "reviewed", "--worktree")
                self.assertIn("not enough disk space", out)
                self.assertIn(reason, out)
                self.assertNotIn("fix or ignore that path", out)

    def test_a_file_outside_the_sparse_checkout_is_recorded(self):
        write(self.repo / "a" / "x.py", "x = 1\n")
        write(self.repo / "b" / "y.py", "y = 1\n")
        git(self.repo, "add", "-A")
        self.commit()
        git(self.repo, "sparse-checkout", "set", "--cone", "a")
        self.assertFalse((self.repo / "b").exists())
        contract = ".prime/agent/contracts/2027-01-01-a.json"  # where they all are
        for name in ("a/x.py", "b/new.py", contract):
            write(self.repo / name, "n = 1\n")
        before = self.git_files()
        out = self.ok("record", "reviewed", "--worktree")
        self.assertEqual(self.git_files(), before)
        self.assertIn(f"New files: {contract}, b/new.py.", out)
        record = commit_guard.load_record(self.repo, "reviewed")
        # What the checkout left out is no deletion.
        self.assertEqual(sorted(record["files"]), [contract, "a/x.py", "b/new.py"])
        git(self.repo, "add", "--all", "--sparse")
        tree = git(self.repo, "write-tree").strip()
        self.assertEqual(tree, record["index_tree"])

    def test_an_unreadable_folder_is_reported(self):
        write(self.repo / "notes.md", "text\n")
        write(self.repo / "data" / "a.py", "a = 1\n")
        if os.geteuid() == 0:  # root can read every folder
            return
        (self.repo / "data").chmod(0)
        self.addCleanup((self.repo / "data").chmod, 0o700)
        for args in (
            ("record", "reviewed", "--worktree"),
            ("tree", "reviewed"),
            ("finish", "reviewed", "--no-contract", "docs"),
        ):
            with self.subTest(args=args):
                out = self.ok(*args)
                self.assertIn("warning: not covered, because unreadable: ", out)
                self.assertIn("'data/'", out)

    def test_unusual_folder_name_and_linked_worktree(self):
        odd = init_repo(self.tmp / 'a:b "c"')
        write(odd / "a.py", "a = 1\n")
        git(odd, "add", "-A")
        self.commit(repo=odd)
        write(odd / "a.py", "a = 2\n")
        linked = self.tmp / "linked"
        git(self.repo, "worktree", "add", "-q", "-b", "feature", str(linked))
        write(linked / "b.py", "b = 1\n")
        for repo in (odd, linked):
            with self.subTest(repo=repo.name):
                tree = self.record_worktree(repo=repo)
                git(repo, "add", "-A")
                self.assertEqual(git(repo, "write-tree").strip(), tree)

    def test_before_the_first_commit(self):
        fresh = init_repo(self.tmp / "fresh")
        write(fresh / "a.py", "a = 1\n")
        out = self.ok("record", "reviewed", "--worktree", repo=fresh)
        self.assertIn("git ls-files -co --exclude-standard", out)
        self.assertNotIn("git diff HEAD", out)
        record = commit_guard.load_record(fresh, "reviewed")
        self.assertEqual(list(record["files"]), ["a.py"])
        write(fresh / "b.py", "b = 1\n")
        out = self.blocked("finish", "reviewed", "--no-contract", "x", repo=fresh)
        self.assertIn("files changed since the 'reviewed' record: b.py;", out)

    def test_other_repositories_inside(self):
        nested = init_repo(self.repo / "nested")
        write(nested / "a.py", "a = 1\n")
        out = self.blocked("record", "reviewed", "--worktree")
        self.assertIn("'nested/' does not have a commit checked out", out)
        self.assertIn("fix or ignore that path", out)
        self.assertNotIn("hint:", out)
        git(nested, "add", "-A")
        self.commit(repo=nested)
        self.assertNotIn("not covered", self.ok("record", "reviewed", "--worktree"))
        write(nested / "a.py", "a = 2\n")
        out = self.ok("record", "reviewed", "--worktree")
        self.assertIn("inside other repositories are not covered: nested;", out)

    def test_unmerged_entries_are_refused(self):
        git(self.repo, "checkout", "-q", "-b", "other")
        write(self.repo / "changed.py", "other\n")
        git(self.repo, "commit", "-qam", "other")
        git(self.repo, "checkout", "-q", "main")
        write(self.repo / "changed.py", "main\n")
        git(self.repo, "commit", "-qam", "main")
        git(self.repo, "merge", "-q", "other", check=False)
        for args in (
            ("record", "reviewed", "--worktree"),
            ("tree", "reviewed"),
            ("finish", "reviewed", "--no-contract", "x"),
        ):
            with self.subTest(args=args):
                out = self.blocked(*args)
                self.assertIn("unmerged index entries: changed.py", out)

    def test_a_merge_that_drops_code_of_others_needs_a_review(self):
        git(self.repo, "checkout", "-q", "-b", "other")
        write(self.repo / "changed.py", "other\n")
        write(self.repo / "same.py", "same\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "other")
        git(self.repo, "checkout", "-q", "main")
        write(self.repo / "same.py", "same\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "main")
        git(self.repo, "merge", "-q", "--no-commit", "--no-ff", "other")
        self.assertEqual(commit_guard.merged_code(self.repo), [])  # as they have it
        git(self.repo, "checkout", "-q", "HEAD", "--", "changed.py")
        self.assertEqual(commit_guard.merged_code(self.repo), ["changed.py"])
        self.ok("record", "reviewed")
        out = self.blocked("verify", "reviewed", "--no-contract", "docs")
        self.assertIn("leaves out code of others, which needs a contract: ch", out)
        self.assertRegex(out, r"FAILED: .*review")

    def test_verify_accepts_the_verdict_when_the_same_content_is_staged(self):
        self.change()
        self.contract("new", "task", "--title", "Task", "--criterion", "works")
        self.contract("set", "task", "c1", "passed", "--evidence", "ran it")
        self.say("reviewed", self.record_worktree(), "approved")
        verify = ("verify", "reviewed", "--contract", "task")
        git(self.repo, "add", "changed.py", ".prime")
        out = self.blocked(*verify)
        self.assertIn("(different: deleted.py, pkg/new file.py)", out)
        git(self.repo, "add", "-A")
        self.assertIn("Approved in the 'reviewed' record", self.ok(*verify))
        self.commit()
        self.ok("check-commit", "reviewed")


class FinishTests(Base):
    def setUp(self):
        super().setUp()
        write(self.repo / "app.py", "print(1)\n")
        write(self.repo / "README.md", "Text\n")
        git(self.repo, "add", "-A")
        self.commit()

    def new_contract(self, slug: str = "task", status: str = "passed") -> None:
        proc = self.contract("new", slug, "--title", slug, "--criterion", "works")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self.contract("set", slug, "c1", status, "--evidence", "ran it")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_finished_work_passes_and_changes_nothing(self):
        write(self.repo / "app.py", "print(2)\n")
        self.new_contract()
        tree = self.record_worktree()
        self.say("reviewed", tree, "approved")
        before = self.git_files()
        out = self.ok("finish", "reviewed")
        self.assertIn("Approved in the 'reviewed' record by qa", out)
        self.assertIn("**Done:**", out)
        self.assertIn("OK: finished.", out)
        self.assertIn("lacks these basic checks: linter for Python", out)
        self.assertIn("in the final answer; do not ask about it now.", out)
        self.assertNotIn("--outgoing", out)
        self.assertEqual(self.git_files(), before)
        data = self.json("finish", "reviewed", "--contract", "task")
        self.assertEqual(
            (data["ok"], data["index_tree"], data["recorded"], data["blocked"]),
            (True, tree, {"reviewed": tree}, []),
        )
        self.assertEqual(data["contract"]["slug"], "task")
        self.assertIn("app.py", data["files"])

    def test_names_the_follow_ups_when_the_work_is_finished(self):
        write(self.repo / "app.py", "print(2)\n")
        self.new_contract()
        tree = self.record_worktree()
        by = ("--tree", tree, "--reviewer", "qa", "--summary", "s")
        self.ok("review", *by, "--verdict", "approved", "--follow-up", "slow at 1M")
        self.assertIn("list them in the final answer: slow at 1M\n", self.ok("finish"))
        self.assertEqual(self.json("finish")["follow_ups"], ["slow at 1M"])
        write(self.repo / "app.py", "print(3)\n")
        self.assertNotIn("slow at 1M", self.blocked("finish"))

    def test_names_the_files_that_changed_after_the_record(self):
        write(self.repo / "app.py", "print(2)\n")
        write(self.repo / "kept.py", "k = 1\n")
        write(self.repo / "gone.py", "g = 1\n")
        self.new_contract()
        self.say("reviewed", self.record_worktree(), "approved")
        write(self.repo / "app.py", "print(3)\n")
        write(self.repo / "new\nline.py", "n = 1\n")
        (self.repo / "gone.py").unlink()
        (self.repo / "kept.py").chmod(0o755)
        out = self.blocked("finish", "reviewed")
        self.assertIn(
            "files changed since the 'reviewed' record: app.py, gone.py, kept.py, "
            "'new\\nline.py'; delete new files",
            out,
        )
        self.assertIn("run `record reviewed --worktree` again and repeat", out)
        self.assertIn("NOT FINISHED", out)
        self.assertIn("runs `finish` again only after a file changed", out)
        self.assertNotIn("Approved in", out)
        # Also after a commit of some of the files.
        git(self.repo, "add", "app.py", "kept.py")
        self.commit()
        data = self.json("finish", "reviewed")
        self.assertEqual(
            data["changed_since_record"],
            ["app.py", "gone.py", "kept.py", "new\nline.py"],
        )
        self.assertIn("HEAD moved since 'reviewed'", " ".join(data["warnings"]))

    def test_a_file_that_a_check_generated_needs_no_new_review(self):
        write(self.repo / "app.py", "print(2)\n")
        self.new_contract()
        self.say("reviewed", self.record_worktree(), "approved")
        generated = write(self.repo / ".coverage", "data\n")
        out = self.blocked("finish", "reviewed")
        self.assertIn(
            "record: .coverage; delete new files that only a check generated and run "
            "`finish` again; after any other change",
            out,
        )
        generated.unlink()
        self.ok("finish", "reviewed")

    def test_a_record_that_git_has_forgotten_does_not_match(self):
        write(self.repo / "README.md", "Better text\n")
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")
        path = self.repo / ".git" / commit_guard.GUARD_DIR / "reviewed.json"
        record = json.loads(path.read_text(encoding="utf-8"))
        write(path, json.dumps({**record, "index_tree": "1" * 40}))
        out = self.blocked("finish", "reviewed", "--no-contract", "docs")
        self.assertIn("files changed since the 'reviewed' record: unknown;", out)

    def test_changes_inside_submodules_are_reported(self):
        inner = init_repo(self.repo / "lib")
        write(inner / "a.py", "a = 1\n")
        git(inner, "add", "-A")
        self.commit(repo=inner)
        write(
            self.repo / ".gitmodules",
            '[submodule "lib"]\n\tpath = lib\n\turl = ./lib\n\tignore = all\n',
        )
        commit = git(inner, "rev-parse", "HEAD").strip()
        entry = ("update-index", "--add", "--cacheinfo", f"160000,{commit},lib")
        git(self.repo, *entry)
        self.new_contract()
        self.say("reviewed", self.record_worktree(), "approved")
        data = self.json("finish", "reviewed")
        self.assertTrue(data["ok"], data["errors"])
        self.assertIn("lib", data["files"])
        self.assertEqual(data["warnings"], [])
        write(inner / "a.py", "a = 2\n")
        out = self.ok("finish", "reviewed")
        self.assertIn("inside other repositories are not covered: lib;", out)

    def test_an_open_finding_counts_without_changed_code(self):
        write(self.repo / "README.md", "Better text\n")
        finish = ("finish", "reviewed", "--no-contract", "docs")
        tree = self.record_worktree()
        self.ok(*finish)
        self.say("reviewed", tree, "changes-requested", "wrong command")
        self.assertIn("wrong command", self.blocked(*finish))

    def test_a_staged_record_counts_and_names_changes_too(self):
        write(self.repo / "app.py", "print(2)\n")
        self.new_contract()
        git(self.repo, "add", "-A")
        self.ok("record", "reviewed")
        self.review()
        self.ok("finish", "reviewed")
        write(self.repo / "more.py", "m = 1\n")
        out = self.blocked("finish", "reviewed")
        self.assertIn("files changed since the 'reviewed' record: more.py;", out)

    def test_code_needs_an_approval_without_open_findings(self):
        write(self.repo / "app.py", "print(2)\n")
        self.new_contract()
        tree = self.record_worktree()
        out = self.blocked("finish", "reviewed")
        self.assertIn(f"changed code has no review verdict for tree {tree}", out)
        self.say("reviewed", tree, "approved")
        self.ok("finish", "reviewed")
        self.ok("record", "security", "--worktree")
        self.say("security", tree, "changes-requested", "SQL injection")
        # Still the same content after a commit without changes to it.
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "empty")
        out = self.blocked("finish", "reviewed")
        self.assertIn("unresolved review findings in 'security'", out)
        self.assertIn("SQL injection", out)
        self.say("security", tree, "approved", "input is a constant")
        self.ok("finish", "reviewed")

    def test_finds_the_contract_of_this_work(self):
        self.new_contract("earlier")
        git(self.repo, "add", "-A")
        self.commit()
        write(self.repo / "app.py", "print(2)\n")
        earlier = next((self.repo / ".prime" / "agent" / "contracts").iterdir())

        def finish(*args: str) -> str:
            self.say("reviewed", self.record_worktree(), "approved")
            _, out, err = self.cli("finish", "reviewed", *args)
            return out + err

        out = finish()
        self.assertIn("no contract is new or changed since HEAD", out)
        self.assertNotIn("--no-contract", out)
        out = finish("--contract", "earlier")
        self.assertIn("earlier.json is unchanged from the previous commit", out)
        # Deleting a finished contract does not make it the contract of this work.
        earlier.unlink()
        self.assertIn("no contract is new or changed since HEAD", finish())
        self.new_contract("task")
        self.assertIn("OK: finished.", finish())
        self.new_contract("second", status="failed")
        out = finish()
        self.assertRegex(out, r"contract '[^']*second.json' is not done \(open:")
        self.assertIn("name this task's contract with --contract", out)
        self.assertIn("OK: finished.", finish("--contract", "task"))
        self.assertIn(
            "contract 'second' is not done (open:", finish("--contract", "second")
        )
        # Finished work of an earlier task does not stop the final check of this one.
        self.new_contract("third")
        proc = self.contract("set", "second", "c1", "passed", "--evidence", "fixed")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("OK: finished.", finish())

    def test_a_blocked_part_does_not_stop_a_commit_but_a_blocked_check_does(self):
        write(self.repo / "app.py", "print(2)\n")
        git(self.repo, "add", "app.py")
        self.ok("record")
        self.review()
        verify = ("verify", "--contract", "stub")
        for served, passes in (
            ("r2", True),
            ("r2, r3", True),
            ("r2, gate", False),
            ("gate", False),
            ("", False),
        ):
            with self.subTest(served=served):
                waiting = {"id": "c4", "status": "blocked", "for": served}
                self.stub_contract(
                    ok=False, open=["c4"], criteria=[waiting], only_blocked=True
                )
                code, out, err = self.cli(*verify)
                self.assertEqual(code, 0 if passes else 1, out + err)
                self.assertIn("is not done", err if passes else out)
                self.assertIn("c4 (blocked)", err if passes else out)

    def test_only_blocked_criteria_may_stay_open(self):
        write(self.repo / "app.py", "print(2)\n")
        self.say("reviewed", self.record_worktree(), "approved")
        finish = ("finish", "reviewed", "--contract", "stub")
        criteria = [{"id": "c1", "status": "passed"}, {"id": "c4", "status": "blocked"}]
        self.stub_contract(
            open=["c4"],
            criteria=criteria,
            only_blocked=True,
            warnings=["warning: c1 was proven before these files changed: app.py"],
        )
        code, out, err = self.cli(*finish)
        self.assertEqual(code, 0, out + err)
        self.assertIn("OK: finished, except for the blocked criteria: c4", out)
        self.assertEqual(
            err, "warning: c1 was proven before these files changed: app.py\n"
        )
        self.assertEqual(self.json(*finish)["blocked"], ["c4"])
        self.stub_contract(open=["c4"], criteria=criteria, gaps=["r2 has no criterion"])
        self.assertIn(
            "contract 'stub' is not done (open: c4 (blocked); r2 has no criterion)",
            self.blocked(*finish),
        )
        self.assertEqual(self.json(*finish)["blocked"], [])

    def test_real_contract_reports_gaps_and_blocked_work(self):
        first = {"for": "r1", "text": "prints 2", "check": "run app.py"}
        second = {"for": "r2", "text": "is online", "check": "open the page"}
        write(self.repo / "app.py", "print(2)\n")
        write(self.repo / "ENVIRONMENT.md", "Runs anywhere.\n")
        for slug, criteria in (("gap", [first]), ("waiting", [first, second])):
            plan = {
                "title": "Task",
                "request": ["print 2", "publish it"],
                "criteria": criteria,
            }
            source = write(self.tmp / "plan.json", json.dumps(plan))
            proc = self.contract("new", slug, "--from", str(source))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.contract("set", slug, "c1", "passed", "--evidence", "ran it")
        self.contract("set", "waiting", "c2", "blocked", "--evidence", "no access")
        self.say("reviewed", self.record_worktree(), "approved")
        out = self.blocked("finish", "reviewed", "--contract", "gap")
        self.assertIn("contract 'gap' is not done (r2 has no criterion)", out)
        out = self.ok("finish", "reviewed", "--contract", "waiting")
        self.assertIn("OK: finished, except for the blocked criteria: c2", out)

    def test_no_contract_only_without_code(self):
        write(self.repo / "README.md", "Better text\n")
        self.record_worktree()
        out = self.blocked("finish", "reviewed")
        self.assertIn('--no-contract "<reason>" is enough', out)
        out = self.ok("finish", "reviewed", "--no-contract", "only text")
        self.assertIn("No contract: only text", out)
        self.assertIn("Changed files: README.md", out)
        self.assertIn(
            "non-empty reason", self.blocked("finish", "reviewed", "--no-contract", " ")
        )
        for name in ("AGENTS.md", "app.py"):
            with self.subTest(name=name):
                write(self.repo / name, "print(2)\n")
                self.say("reviewed", self.record_worktree(), "approved")
                out = self.blocked("finish", "reviewed", "--no-contract", "small")
                self.assertIn("--no-contract is only for work without code", out)
                self.assertIn(f"changed code: {name}; if this task changed none", out)
                (self.repo / name).unlink()

    def test_nothing_uncommitted_and_missing_record(self):
        out = self.blocked("finish", "reviewed")
        self.assertIn("nothing is uncommitted", out)
        self.assertIn("`verify` before and `check-commit` after the commit", out)
        write(self.repo / "app.py", "print(2)\n")
        out = self.blocked("finish", "reviewed", "--no-contract", "x")
        self.assertIn("no record for label 'reviewed'", out)
        self.assertIn("--worktree when the work stays uncommitted", out)


class CliTests(Base):
    def test_cli_json(self):
        write(self.repo / "a.md", "a = 1\n")
        git(self.repo, "add", "a.md")

        def run(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-B", str(SCRIPT), *args],
                cwd=self.repo,
                capture_output=True,
                text=True,
                check=False,
            )

        proc = run("record", "reviewed", "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        tree = json.loads(proc.stdout)["index_tree"]
        proc = run("--json", "verify", "reviewed", "--no-contract", "test")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(
            (data["ok"], data["index_tree"], data["recorded"]),
            (True, tree, {"reviewed": tree}),
        )
        self.assertEqual(data["contract"]["staged"], ["A a.md"])
        proc = run("check-commit", "reviewed", "--json")
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(json.loads(proc.stdout)["ok"])
        self.assertIn("cannot resolve commit 'HEAD'", proc.stderr)


if __name__ == "__main__":
    unittest.main()
