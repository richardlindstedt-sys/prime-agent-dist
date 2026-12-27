"""Tests for next_step.py: python3 -B -m unittest test_next_step"""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import next_step  # noqa: E402

SKILLS = "python3 ~/.prime/agent/skills"
ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "T",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "T",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}
TEST = "import unittest, app\n\n\nclass T(unittest.TestCase):\n    def test_app(self):\n        self.assertEqual(app.X, {})\n"


class Base(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        env = {**ENV, "HOME": str(self.tmp / "home")}
        old = {name: os.environ.get(name) for name in env}
        os.environ.update(env)
        self.addCleanup(self.restore, old)
        self.seen: list[str] = []
        self.steps: list[dict] = []

    @staticmethod
    def restore(old: dict[str, str | None]) -> None:
        for name, value in old.items():
            os.environ.pop(name, None)
            if value is not None:
                os.environ[name] = value

    def sh(self, command: str, expect: int = 0, stdin: str = "") -> str:
        """Run a command as the steps print it, with the scripts of this folder."""
        python = f"{shlex.quote(sys.executable)} -B {shlex.quote(str(HERE.parent))}"
        done = subprocess.run(
            ["sh", "-c", command.replace(SKILLS, python)],
            cwd=self.repo,
            input=stdin,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(done.returncode, expect, done.stdout + done.stderr)
        return done.stdout

    def write(self, name: str, text: str) -> None:
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def init(self) -> None:
        self.sh("git init -q -b main")
        self.write("app.py", "X = 1\n")
        self.write("test_app.py", TEST.format(1))
        self.write("README.md", "App\n")
        self.sh("git add -A && git commit -qm start")

    def step(self, *args: str) -> dict:
        out = io.StringIO()
        with redirect_stdout(out):
            code = next_step.main(["--repo", str(self.repo), "--json", *args])
        self.assertEqual(code, 0, out.getvalue())
        data = json.loads(out.getvalue())
        self.seen.append(data["step"])
        self.steps.append(data)
        return data

    def text(self, *args: str) -> str:
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(next_step.main(["--repo", str(self.repo), *args]), 0)
        return out.getvalue()

    def new(self, slug: str = "task", *criteria: str) -> None:
        texts = criteria or ("X is 2",)
        options = " ".join(f"--criterion {shlex.quote(text)}" for text in texts)
        new = f"{SKILLS}/agentic-code-qa/contract.py new {slug} --json --title T"
        self.sh(f"{new} {options}")

    def commands(self, step: dict) -> list[str]:
        """The first command of each point of a step."""
        found = [
            re.findall(r"`((?:python3 ~/|git )[^`]+)`", text) for text in step["do"]
        ]
        return [commands[0] for commands in found if commands]

    def follow(
        self,
        *args: str,
        verdicts: tuple[str, ...] = ("approved",),
        files: str = "app.py test_app.py",
    ) -> dict:
        """Do only what the steps say, until DONE."""
        left = list(verdicts)
        options = list(args)
        for _ in range(25):
            step = self.step(*options)
            if step["step"] == "done":
                return step
            commands = self.commands(step)
            if step["step"] == "prove":
                self.write("app.py", "X = 2\n")
                self.write("test_app.py", TEST.format(2))
                check = f"{sys.executable} -B -m unittest test_app"
                commands = [commands[0].replace("<command>", check)]
            elif step["step"] == "fix":
                self.write("app.py", f"X = 2  # {len(left)}\n")
                commands = []
            elif step["step"] == "review":
                verdict = left.pop(0)
                if verdict == "skipped":
                    commands = [re.findall(r"`(.+?)`", step["notes"][1])[0]]
                commands = [
                    commands[-1]
                    .replace("<name>", "qa")
                    .replace("approved|changes-requested", verdict)
                    .replace("<what they checked and found>", "looked at it")
                    .replace("<their words>", "just ship it")
                ]
            elif step["step"] == "push":
                commands = [c for c in commands if c.startswith("git push")]
            said = ""
            for command in commands:
                command = command.replace("<files of this task>", files)
                said = self.sh(command.replace("<message>", "Change X"))
            options = shlex.split(step["then"].partition("next_step.py ")[2])
            if step["step"] in next_step.LEADS_ON:
                # The last command says the same, without being asked.
                now = self.text(*options)
                self.assertTrue(said.endswith(f"\n{now}"), f"{said}\n---\n{now}")
        self.fail(f"no end: {self.seen}")


class FollowTests(Base):
    """The printed commands alone lead from a contract to the end."""

    def test_uncommitted_work(self) -> None:
        self.init()
        self.assertEqual(self.step()["step"], "start")
        self.new()
        done = self.follow()
        self.assertEqual(self.seen, ["start", "prove", "record", "review", "done"])
        self.assertIn("stays uncommitted", done["title"])
        self.assertIsNone(done["then"])
        self.assertEqual(self.sh("git log --format=%s"), "start\n")
        self.assertEqual(self.sh("git diff --cached --name-only"), "")
        self.assertIn("Did the user ask for a commit or a push?", done["do"][0])
        # The next task does not end because this one is finished.
        start = self.step("--until", "commit")
        self.assertEqual(start["step"], "start")
        self.assertIn("not committed: task. Is your task", start["notes"][0])
        self.assertIn("--contract <slug> --until commit`", start["notes"][0])
        self.new("second")
        self.assertIn("This is contract second: T.", self.step()["notes"][-1])
        # A finished contract that was never followed to its end is not taken for it.
        (self.repo / ".git/prime-agent-next").rename(self.tmp / "old")
        (self.repo / self.steps[-1]["contract"]).unlink()
        step = self.step()
        self.assertEqual(step["step"], "choose")
        self.assertIn("Finished contracts: task.", step["do"][0])
        self.assertFalse((self.repo / ".git/prime-agent-next").exists())

    def test_a_commit_after_a_round_of_fixes(self) -> None:
        self.init()
        self.new()
        done = self.follow(
            *("--contract", "task", "--until", "commit"),
            verdicts=("changes-requested", "approved"),
        )
        self.assertEqual(
            self.seen,
            ["prove", "stage", "review", "fix", "repeat"]
            + ["stage", "review", "commit", "done"],
        )
        self.assertRegex(done["title"], r"^commit \w+ is made$")
        self.assertNotIn("Say in the final answer", "\n".join(done["do"]))
        self.assertEqual(self.sh("git log --format=%s"), "Change X\nstart\n")
        self.assertEqual(self.sh("git status --porcelain"), "")

    def test_the_user_can_skip_the_review(self) -> None:
        self.init()
        self.new()
        said = 'no review approved this, because the user decided so: this work ("just ship it").'
        done = self.follow(verdicts=("skipped",))
        self.assertEqual(self.seen, ["prove", "record", "review", "done"])
        self.assertIn(said, "\n".join(done["do"]))
        # The commit of the same code needs no second decision.
        self.seen.clear()
        done = self.follow("--contract", "task", "--until", "commit", verdicts=())
        self.assertEqual(self.seen, ["stage", "commit", "done"])
        commit = self.sh("git rev-parse HEAD")[:12]
        said = f'decided so: commit {commit} ("just ship it").'
        self.assertIn(said, "\n".join(done["do"]))
        self.assertEqual(self.sh("git status --porcelain"), "")
        # Later commits, here a merge and documentation, do not hide that.
        self.sh("git init -q --bare ../remote && git remote add origin ../remote")
        self.sh(
            "git push -q -u origin HEAD~:refs/heads/main && git checkout -qb x HEAD~"
        )
        self.sh("git commit -q --allow-empty -m theirs && git checkout -q -")
        self.sh("git merge -q --no-ff -m merge x")
        self.write("README.md", "Text\n")
        self.follow("--no-contract", "--until", "push", files="README.md")
        (push,) = [step for step in self.steps if step["step"] == "push"]
        self.assertIn(said, "\n".join(push["notes"]))
        done = self.step("--contract", "task", "--until", "commit")
        self.assertEqual(done["step"], "done")
        self.assertIn(said, "\n".join(done["do"]))
        # Once it is pushed, other work does not name it again, to no remote.
        self.sh("git remote add other ../other && git checkout -qb new")
        self.write("README.md", "More\n")
        self.follow("--no-contract", "--until", "commit", files="README.md")
        push = self.step("--no-contract", "--until", "push")
        self.assertEqual(push["step"], "push")
        self.assertNotIn("no review approved", "\n".join(push["notes"]))

    def test_a_contract_that_git_ignores_does_not_stop_the_commit(self) -> None:
        self.write(".gitignore", ".prime/\n")
        self.init()
        self.new()
        self.follow("--contract", "task", "--until", "commit")
        self.assertEqual(self.seen, ["prove", "stage", "review", "commit", "done"])
        self.assertIn(self.steps[-1]["contract"], self.sh("git ls-files"))

    def test_a_push_asks_about_missing_checks_and_looks_for_secrets(self) -> None:
        self.init()
        self.sh("git init -q --bare ../origin.git && git remote add up ../origin.git")
        self.new()
        self.follow("--contract", "task", "--until", "push")
        self.assertEqual(self.seen[-4:], ["review", "commit", "push", "done"])
        self.assertEqual(
            self.sh("git --git-dir ../origin.git rev-parse main"),
            self.sh("git rev-parse HEAD"),
        )
        push = "\n".join(self.steps[-2]["do"])
        for text in ("linter for Python", "never ask again", "nobody can answer"):
            self.assertIn(text, push)
        self.assertRegex(push, r"supply_chain\.py --commit \w+ --outgoing up`\. Exit 1")
        self.assertIn("git push -u up main", push)

    def test_a_push_first_takes_in_what_others_pushed(self) -> None:
        self.init()
        self.sh("git init -q --bare -b main ../o.git && git remote add up ../o.git")
        self.sh("git push -qu up main && git clone -q ../o.git ../other")
        self.assertIn("`git fetch`", self.step()["do"][0])
        self.new()
        with mock.patch.object(self, "step", side_effect=self.until_push):
            self.follow("--contract", "task", "--until", "push")
        other = "cd ../other && echo 'Y = 1' > other.py && git add -A && git commit -qm"
        self.sh(f"{other} 'Of others' && git push -q")
        push = self.step("--contract", "task")
        self.assertEqual(push["step"], "push")
        self.assertIn("rejected because", " ".join(push["notes"]))
        self.sh("git push up main", expect=1)
        self.sh("git fetch -q")
        args = ("--contract", "task")
        step = self.step(*args)
        self.assertEqual(step["step"], "merge")
        self.assertRegex(step["do"][0], r"not here: \w+ Of others\. Merge")
        start, abort, add = self.commands(step)
        self.assertIn("--abort", abort)
        self.sh(start)
        # Asked again before the criterion is there, it does not start a second merge.
        self.assertIn("Do not start it again", self.step(*args)["do"][0])
        self.sh(add)
        done = self.follow(*args, files="app.py test_app.py other.py")
        # Without a conflict, the checks on the merged files are enough.
        steps = ["prove", "stage", "commit", "push", "done"]
        self.assertEqual(self.seen[-5:], steps)
        self.pushed_merge(done)

    def pushed_merge(self, done: dict) -> None:
        self.assertIn("is pushed", done["title"])
        self.assertEqual(self.sh("git log --first-parent --format=%p -1").count(" "), 1)
        self.assertEqual(self.sh("git diff HEAD up/main"), "")

    def test_a_push_of_documentation_takes_in_code_of_others(self) -> None:
        self.init()
        self.sh("git init -q --bare -b main ../o.git && git remote add up ../o.git")
        self.sh("git push -qu up main && git clone -q ../o.git ../other")
        self.write("README.md", "More\n")
        for name, contract in (("other.md", False), ("other.py", True)):
            with self.subTest(name=name):
                self.write("README.md", f"{name}\n")
                self.sh("git add README.md")
                self.sh(f"{SKILLS}/version-control-workflows/commit_guard.py record")
                step = self.step("--no-contract", "--until", "push")
                self.sh(self.commands(step)[0].replace("<message>", "Docs"))
                push = f"git pull -q && echo '# x' > {name} && git add -A"
                self.sh(
                    f"cd ../other && {push} && git commit -qm {name} && git push -q"
                )
                self.sh("git fetch -q")
                step = self.step("--no-contract", "--until", "push")
                self.assertEqual(step["step"], "merge")
                self.assertEqual("contract.py new" in "".join(step["do"]), contract)
                for command in self.commands(step):
                    if "--abort" not in command:
                        self.sh(command)
                then = shlex.split(step["then"].partition("next_step.py ")[2])
                self.assertEqual("--contract" in then, contract)
                if contract:  # left out, and asked without the new contract
                    self.write("README.md", "Later\n")
                    self.sh(f"git rm -q -f --cached {name} && git add README.md")
                    step = self.step("--no-contract", "--until", "push")
                    self.assertIn(f"code of others: {name}. Never", step["do"][0])
                    self.sh(f"git checkout -q HEAD README.md && git add {name}")
                self.pushed_merge(self.follow(*then, files=name))

    def until_push(self, *args: str) -> dict:
        step = Base.step(self, *args)
        return {**step, "step": "done"} if step["step"] == "push" else step

    def test_documentation_needs_no_contract(self) -> None:
        self.init()
        self.sh("git init -q --bare ../origin.git && git remote add up ../origin.git")
        nothing = self.step("--no-contract", "--until", "push")
        self.assertEqual(nothing["title"], "do the work")
        self.assertIn("in a commit already", nothing["do"][1])
        self.write("notes.txt", "mine\n")
        nothing = self.step("--no-contract", "--until", "push")
        self.assertEqual(nothing["step"], "stage")
        self.assertIn("in a commit already", nothing["notes"][1])
        (self.repo / "notes.txt").unlink()
        self.write("README.md", "App, better\n")
        self.seen.clear()
        self.follow("--no-contract", files="README.md")
        self.assertEqual(self.seen, ["done"])
        self.assertIn("Did the user ask for a commit", self.steps[-1]["do"][0])
        self.seen.clear()
        self.follow("--no-contract", "--until", "push", files="README.md")
        self.assertEqual(self.seen, ["stage", "commit", "push", "done"])
        self.assertIn("rlm.harness.create_memory(", "\n".join(self.steps[-1]["do"]))
        # A change after that commit belongs to a new task, an older one does not.
        self.write("README.md", "App, even better\n")
        for until in ("commit", "push"):
            step = self.step("--no-contract", "--until", until)
            self.assertEqual(step["step"], "stage")
        os.utime(self.repo / "README.md", (0, 0))
        done = self.step("--no-contract", "--until", "push")
        self.assertEqual(done["step"], "done")
        self.assertIn("Not committed: README.md. Did this task change", done["do"][0])
        self.write("app.py", "X = 3\n")
        for until in ("finish", "commit"):
            self.sh("git add -A")
            step = self.step("--no-contract", "--until", until)
            self.assertEqual(step["step"], "start")
            self.assertIn("Code is changed: app.py. Did this", step["notes"][0])
            self.assertIn("leave it alone", step["notes"][0])

    def test_a_repository_without_a_commit(self) -> None:
        self.sh("git init -q -b main")
        self.assertEqual(self.step()["step"], "start")
        self.new()
        self.follow("--contract", "task", "--until", "commit")
        self.assertEqual(self.seen[1:], ["prove", "stage", "review", "commit", "done"])
        self.assertEqual(self.sh("git status --porcelain"), "")


class StepTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.init()

    def set(self, criterion: str, status: str, evidence: str = "seen") -> None:
        self.sh(
            f"{SKILLS}/agentic-code-qa/contract.py set task {criterion} {status} "
            f"--json --evidence {shlex.quote(evidence)}"
        )

    def change(self, text: str = "X = 2\n") -> None:
        self.write("app.py", text)

    def approve(self, verdict: str = "approved") -> None:
        guard = f"{SKILLS}/version-control-workflows/commit_guard.py"
        tree = json.loads(self.sh(f"{guard} record reviewed --json"))["index_tree"]
        self.sh(
            f"{guard} review reviewed --tree {tree} --reviewer qa --verdict {verdict} "
            "--summary checked --json"
        )

    def test_the_ending_is_remembered_for_its_contract_only(self) -> None:
        self.new()
        self.assertIn("only if the user asked", self.text())
        # Without a name the ending could be meant for another task.
        choose = self.step("--until", "push")
        self.assertIn("Unfinished contracts: task.", choose["do"][0])
        self.assertTrue(choose["then"].endswith("--contract <slug> --until push"))
        self.assertEqual(self.step()["until"], "finish")
        self.step("--contract", "task", "--until", "push")
        text = self.text()
        self.assertIn("The task ends with: a push.", text)
        self.assertRegex(
            text, r"\nThe last command prints .* run: python3 ~/\S+ --contract task\n$"
        )
        self.new("other")
        choose = self.step()
        self.assertEqual(choose["step"], "choose")
        self.assertIn("other, task", choose["do"][0])
        self.assertTrue(choose["then"].endswith("--contract <slug>"))
        choose = self.step("--until", "commit")
        self.assertTrue(choose["then"].endswith("--contract <slug> --until commit"))
        self.assertEqual(self.step("--contract", "other")["until"], "finish")
        self.assertEqual(self.step("--contract", "task")["until"], "push")

    def test_requested_behavior_comes_first_and_failures_before_that(self) -> None:
        self.write("Makefile", "check:\n\tpython3 -m unittest\n")
        self.new("task", "one", "two", "three", "four")
        first = self.step()
        self.assertIn("one of 5 open", first["title"])
        self.assertIn("The criterion: one", first["do"][0])
        self.assertIn("parallel", first["notes"][0])
        self.assertRegex(first["do"][2], r"open: c2 \(two\); .*together: `c1,c2`")
        self.set("c3", "failed", "wrong color")
        step = self.step()
        self.assertIn("The criterion: three", step["do"][0])
        self.assertIn("It failed: wrong color.", step["do"][1])
        self.assertIn("Did the same fail before your change already", step["do"][2])
        self.assertIn("name them in the final answer", step["do"][2])
        for number in range(1, 5):
            self.set(f"c{number}", "passed")
        self.assertIn("make check", self.step()["do"][0])

    def test_documentation_sources_come_back_when_they_matter(self) -> None:
        source = {"type": "path", "location": ".", "name": "House style"}
        self.write(".prime/agent/docs-source.json", json.dumps(source))
        self.new("docs")
        args = ("--contract", "docs")
        first = self.step(*args)["do"]
        self.assertIn('Follow the rules in "House style".', first[1])
        self.assertIn("contract.py run docs c1", "\n".join(first))
        contract = f"{SKILLS}/agentic-code-qa/contract.py"
        self.sh(f"{contract} set docs c1 passed --evidence tested")
        second = "\n".join(self.step(*args)["do"])
        self.assertIn('these documentation sources: c2 ("House style")', second)
        self.assertIn("docs_search.py <3 to 6 words>", second)
        self.assertIn("contract.py set docs c2 passed --evidence", second)
        self.assertNotIn("<command>", second)
        self.sh(f"{contract} set docs c2 n/a --evidence 'covers other parts'")
        self.sh(f"{contract} set docs c1 failed --evidence broken")
        self.assertNotIn("House style", "\n".join(self.step(*args)["do"]))

    def test_several_documentation_sources_are_one_step(self) -> None:
        sources = [
            {"type": "path", "location": place, "name": place}
            for place in ("api", "style")
        ]
        self.write("api/a.md", "a\n")
        self.write("style/s.md", "s\n")
        self.write(".prime/agent/docs-source.json", json.dumps({"sources": sources}))
        self.new("docs")
        contract = f"{SKILLS}/agentic-code-qa/contract.py"
        self.sh(f"{contract} set docs c1 passed --evidence tested")
        step = self.step("--contract", "docs")
        self.assertIn('c2 ("api"), c3 ("style")', step["do"][0])
        others = re.findall(r"`(python3 \S+contract\.py set [^`]+)`", step["do"][2])[1]
        others = others.replace("<their IDs>", "c2,c3")
        said = self.sh(others.replace("<reason>", "nothing applies"))
        self.assertIn("c2, c3 are n/a", said)
        self.assertIn("\nNEXT STEP: ", said)

    def script(
        self, name: str, folder: Path | None = None, checked: bool = False
    ) -> Path:
        path = (folder or self.tmp / "home") / ".prime/agent/skills" / name
        (path / "scripts").mkdir(parents=True)
        text = f"---\nname: {name}\ndescription: Adds numbers. Use when adding.\n---\n"
        (path / "SKILL.md").write_text(text)
        (path / "scripts/add.py").write_text("print(1)\n")
        if checked:
            files = next_step.LIBRARY["Script"](path, "").fingerprint()
            stamp = {"files": files, "tests": 1, "on": "2026-01-02"}
            (path / ".checked").write_text(json.dumps(stamp))
        return path

    def test_the_first_step_names_the_scripts_of_the_library(self) -> None:
        start = "\n".join(self.step()["do"])
        self.assertNotIn("script library", start)
        self.script("add-numbers", checked=True)
        self.script("only-here", self.repo, checked=True)
        self.script("project-docs")  # as setup installs it
        self.script("of-the-user")  # no check, so not from the library
        start = "\n".join(self.step()["do"])
        self.assertIn(
            "has: only-here (for this project, checked 2026-01-02): Adds numbers. Use "
            "when adding.; add-numbers (for all projects, checked",
            start,
        )
        self.assertNotIn("project-docs (", start)
        self.assertNotIn("of-the-user", start)

    def test_a_project_that_starts_with_this_setup_is_not_taken_over(self) -> None:
        self.sh("git init -q ../new")
        look = f"cd ../new && {SKILLS}/agentic-code-qa/next_step.py --arrive"
        self.assertIn("READY", self.sh(look))
        self.sh("cd ../new && echo 'A = 1' > a.py && git add -A && git commit -qm x")
        self.assertIn("READY", self.sh(look))

    def test_a_new_clone_asks_once_for_what_it_needs(self) -> None:
        look = lambda *more: self.step("--arrive", *more)  # noqa: E731
        self.assertIn("take over this project", look()["do"][0])
        self.assertIn("--arrive`", "\n".join(self.step()["do"]))
        self.assertFalse((self.repo / ".git/prime-agent-next").exists())
        self.assertEqual(look("asked")["step"], "ready")
        self.assertNotIn("--arrive`", "\n".join(self.step()["do"]))
        table = "# Environment\n\nOnce after cloning: `./setup`\n\n## Tools\n\n"
        self.write("ENVIRONMENT.md", f"{table}| no-such-tool | 1 | `get it` |\n")
        step = look()
        self.assertEqual(step["step"], "arrive")
        self.assertIn("(1) tool no-such-tool 1", step["do"][0])
        # Whoever wrote the file has done that already.
        self.assertNotIn("./setup", step["do"][0])
        self.assertRegex(step["then"], r"--arrive asked$")
        self.assertNotIn("The task ends", self.text("--arrive"))
        look("asked")
        # A clone knows nothing of that, but its worktrees do.
        self.sh("git add -A && git commit -qm x && git worktree add -q ../tree")
        self.sh("git clone -q . ../clone")
        for name, steps in (("tree", "ready"), ("clone", "arrive")):
            out = io.StringIO()
            with redirect_stdout(out):
                next_step.main(["--repo", str(self.tmp / name), "--arrive", "--json"])
            self.assertEqual(json.loads(out.getvalue())["step"], steps)
        self.assertIn("(2) once after cloning: `./setup`", out.getvalue())
        # What turns the hook on is asked once, not as two questions.
        self.write(".githooks/pre-push", "#!/bin/sh\n")
        on = "git config --local core.hooksPath .githooks"
        self.write("ENVIRONMENT.md", f"Once after cloning: `{on}`\n")
        self.sh("git add -A && git commit -qm hook && git clone -q . ../hooked")
        out = io.StringIO()
        with redirect_stdout(out):
            next_step.main(["--repo", str(self.tmp / "hooked"), "--arrive", "--json"])
        asked = "\n".join(json.loads(out.getvalue())["do"])
        self.assertIn(f"once after cloning: `{on}`", asked)
        self.assertNotIn("Git hook is off", asked)
        self.sh("git reset -q --hard HEAD~")
        # Another branch needs less; back on this one the answer still counts.
        self.write("ENVIRONMENT.md", table)
        self.assertEqual(look()["step"], "ready")
        self.write("ENVIRONMENT.md", f"{table}| no-such-tool | 1 | `new way` |\n")
        self.assertEqual(look()["step"], "ready")
        # So does a no to the takeover when the files of other agents change.
        (self.repo / "ENVIRONMENT.md").unlink()
        self.write("GEMINI.md", "x\n")
        self.assertEqual(look()["step"], "ready")
        config = self.tmp / "home/.prime/agent/docs-source.json"
        config.parent.mkdir(parents=True)
        config.write_text('{"type": "path", "location": "/no/such", "name": "Guide"}')
        self.assertRegex("".join(look()["do"]), r"source Guide \(\S+\): ")
        self.assertEqual(look("--no-docs-sources")["step"], "ready")
        text = "\n".join(self.step("--no-docs-sources")["do"])
        for script in ("repo_scan.py", "contract.py new", "next_step.py"):
            self.assertIn(f"{script} --no-docs-sources", text)
            self.assertNotRegex(text, rf"{script}(?! --no-docs)")

    def test_what_a_clone_would_lack_is_named_before_the_review(self) -> None:
        config = self.tmp / "home/.prime/agent/docs-source.json"
        config.parent.mkdir(parents=True)
        config.write_text(f'{{"type": "path", "location": "{HERE}", "name": "Guide"}}')
        self.write(".gitignore", "ENVIRONMENT.md\n")
        self.write("ENVIRONMENT.md", "# Environment\n")
        self.new("left")
        self.write("app.py", "X = 2\n")
        for number in ("c1", "c2"):
            self.sh(
                f"{SKILLS}/agentic-code-qa/contract.py set left {number} passed "
                "--evidence x"
            )
        step = self.step("--contract", "left")
        self.assertEqual(step["step"], "record")
        self.assertIn(
            "ENVIRONMENT.md is ignored by Git; the documentation", step["do"][0]
        )
        self.assertIn("source Guide is only in the user's own", step["do"][0])
        self.assertIn("as one line below Lessons", step["do"][1])

    def test_a_finished_task_asks_once_for_lessons_and_scripts(self) -> None:
        self.script("long-ago")
        os.utime(self.tmp / "home/.prime/agent/skills/long-ago/SKILL.md", (0, 0))
        os.utime(self.tmp / "home/.prime/agent/skills/long-ago/scripts/add.py", (0, 0))
        self.new("learn")
        self.write("app.py", "X = 2\n")
        args = ("--contract", "learn")
        self.sh(
            f"{SKILLS}/agentic-code-qa/contract.py set learn c1 passed --json "
            "--evidence x"
        )
        learn = self.step(*args)
        self.assertEqual(learn["step"], "record")
        self.assertIn("starter (`script-library` skill)", learn["do"][0])
        self.assertIn("record reviewed --worktree", learn["do"][1])
        self.assertEqual(len(self.step(*args)["do"]), 1)
        # A script that this task saved without a check is named, but blocks nothing.
        self.script("add-numbers")
        # So is one that was checked and changed after that.
        self.script("changed")
        stamp = self.tmp / "home/.prime/agent/skills/changed/.checked"
        stamp.write_text('{"files": "other", "on": "2026-01-01"}')
        for _ in range(2):
            step = self.step(*args)
            self.assertEqual(step["step"], "check-script")
            self.assertRegex(step["do"][0], r"library\.py check add-numbers`$")
            self.assertRegex(step["do"][1], r"library\.py check changed`$")
        review = self.follow(*args)
        self.assertEqual(self.seen[-3:], ["record", "review", "done"])
        given = next(s for s in self.steps if s["step"] == "review")["do"][1]
        self.assertRegex(given, r"skills/add-numbers, \S+/skills/changed\)")
        done = "\n".join(review["do"])
        self.assertIn("not checked: add-numbers, changed.", done)
        self.assertIn("Learned something since then", done)
        self.assertNotIn("long-ago", done + given)

    def test_every_part_of_the_request_needs_a_criterion(self) -> None:
        plan = {
            "title": "T",
            "request": ["a", "b"],
            "criteria": [{"for": "r1", "text": "x", "check": "y"}],
        }
        self.sh(
            f"{SKILLS}/agentic-code-qa/contract.py new task --from -",
            stdin=json.dumps(plan),
        )
        step = self.step()
        self.assertEqual(step["step"], "cover")
        self.assertIn("r2 has no criterion", step["do"][0])

    def test_blocked_work_does_not_stop_the_rest(self) -> None:
        self.new("task", "one", "two")
        self.set("c2", "blocked", "needs the password of the shop")
        self.change()
        self.assertIn("The criterion: one", self.step()["do"][0])
        self.set("c1", "passed")
        done = self.follow()
        self.assertIn("c2: needs the password of the shop", "\n".join(done["do"]))

    def test_a_blocked_project_check_needs_an_exception_for_a_commit(self) -> None:
        self.new("task", "one")
        self.set("c1", "blocked", "no access")
        self.change()
        self.sh("git add -A")
        self.approve()
        step = self.step("--contract", "task", "--until", "commit")
        self.assertEqual(step["step"], "commit")
        self.assertIn("Only the user can allow an exception", "\n".join(step["notes"]))

    def test_the_same_step_again_and_again_is_noticed(self) -> None:
        self.new()
        for _ in range(2):
            self.assertNotIn("times", self.text())
        self.assertIn("This same step came 3 times. Do not just repeat", self.text())
        self.set("c1", "failed")
        self.assertNotIn("times", self.text())

    def test_unstaged_files_and_hooks_are_named(self) -> None:
        self.new()
        self.change()
        self.set("c1", "passed")
        self.write("notes.txt", "mine\n")
        step = self.step("--contract", "task", "--until", "commit")
        self.assertEqual(step["step"], "stage")
        self.assertIn("notes.txt", step["notes"][0])
        self.assertNotIn("git hook run", "\n".join(step["do"]))
        self.sh("git add app.py .prime")
        self.write(".git/hooks/pre-commit", "#!/bin/sh\n")
        (self.repo / ".git/hooks/pre-commit").chmod(0o755)
        step = self.step()
        self.assertIn("`git hook run pre-commit`", step["do"][-2])
        self.assertIn("record reviewed`", step["do"][-1])
        self.approve()
        step = self.step()
        self.assertEqual(step["step"], "commit")
        self.assertIn("pre-commit", step["do"][0])
        self.assertIn('--hooks-checked "ran pre-commit on the', step["do"][1])
        self.assertIn("Not part of the commit: notes.txt", step["notes"][0])
        # A staged file that changed after the review has to be staged again.
        self.approve("changes-requested")
        self.assertNotIn("library", "\n".join(self.step()["do"]))
        # A script of the library is not in the tree, so the same one is judged again.
        self.script("add-numbers")
        self.assertEqual(self.step()["step"], "check-script")
        self.assertEqual(self.step()["step"], "check-script")
        fix = self.step()
        self.assertEqual(fix["step"], "fix")
        self.assertIn("new verdict for the same tree", fix["do"][-1])
        self.approve()
        self.assertEqual(self.step()["step"], "commit")
        self.approve("changes-requested")
        self.assertEqual(self.step()["step"], "fix")
        self.write("app.py", "X = 2  # fixed\n")
        self.assertEqual(self.step()["step"], "stage")

    def test_a_hook_that_formats_runs_before_the_review(self) -> None:
        hook = self.repo / ".git/hooks/pre-commit"
        self.write(".git/hooks/pre-commit", "#!/bin/sh\nsed -i 's/  *$//' app.py\n")
        hook.chmod(0o755)
        self.write("Makefile", "check:\n\ttrue\n")
        self.sh("git add Makefile && git commit -qm make")
        self.new()
        self.change("X = 2   \n")
        self.set("c1", "passed")
        gate = self.step("--contract", "task")
        self.assertIn("format yours the same way now", gate["do"][1])
        gate = self.step("--contract", "task", "--until", "commit")
        self.assertIn(f"The commit will run {hook}", gate["do"][1])
        self.sh("git add app.py && git hook run pre-commit && git add app.py")
        self.set("c2", "passed")
        self.follow("--contract", "task", files="app.py")
        self.assertEqual(self.seen[-4:], ["stage", "review", "commit", "done"])
        self.assertEqual(self.sh("git show HEAD:app.py"), "X = 2\n")

    def test_the_approval_lasts_until_the_code_changes(self) -> None:
        self.write("own.py", "Y = 1\n")
        self.sh("git add own.py && git commit -qm own")
        self.new()
        self.change()
        self.write("own.py", "Y = 2\n")  # by the user, while the task runs
        self.set("c1", "passed")
        self.follow("--contract", "task")
        self.assertEqual(self.seen[-3:], ["record", "review", "done"])
        # "Commit it", without the file of the user, and after another check.
        self.set("c1", "passed", "seen once more")
        self.seen.clear()
        self.follow("--contract", "task", "--until", "commit", files="app.py")
        self.assertEqual(self.seen, ["stage", "commit", "done"])
        self.assertEqual(self.sh("git status --porcelain"), " M own.py\n")

    def test_files_that_were_changed_before_the_task_are_named(self) -> None:
        self.write("own.py", "Y = 1\n")
        self.write("test_app.py", "half done\n")
        self.new()
        self.change()
        notes = "\n".join(self.step("--contract", "task")["notes"])
        self.assertIn("changes before this task: own.py, test_app.py. Keep", notes)
        self.set("c1", "failed")
        self.assertIn("in own.py, test_app.py? Then do not", self.step()["do"][2])
        self.set("c1", "passed")
        step = self.step("--contract", "task", "--until", "commit")
        self.assertIn("own.py, test_app.py. Leave those out", "".join(step["notes"]))
        self.sh("git add app.py .prime")
        record = f"{SKILLS}/version-control-workflows/commit_guard.py record --json"
        self.sh(record)
        # The commit has only what is staged, so the reviewer sees nothing else.
        self.assertNotIn("own.py", self.step()["do"][1])
        self.sh(f"{record} --worktree")
        done = ("--contract", "task", "--until", "finish")
        said = "that own.py, test_app.py had uncommitted changes before this task. The "
        self.assertIn(f"{said}approval covers them too", self.step(*done)["do"][1])
        (self.repo / "own.py").unlink()
        self.sh(f"{record} --worktree")
        self.assertIn("that test_app.py had", self.step(*done)["do"][1])

    def test_documentation_that_was_left_out_becomes_a_commit(self) -> None:
        self.new()
        self.change()
        self.write("NEW.md", "New\n")
        self.set("c1", "passed")
        until = ("--contract", "task", "--until", "commit")
        done = self.follow(*until, files="app.py")
        self.assertIn("Not committed: NEW.md. Did this task", done["do"][0])
        again = re.findall(r"next_step\.py ([^`]+)`", done["do"][0])[0]
        self.sh("git add NEW.md")
        self.follow(*shlex.split(again), files="NEW.md")
        self.assertEqual(self.sh("git show --format= --name-only"), "NEW.md\n")

    def test_code_that_was_left_out_opens_the_contract_again(self) -> None:
        for slug, proof in (
            ("one", "run one c1 -- test -f one.py"),
            ("two", "set two c1 passed --evidence tested"),
        ):
            with self.subTest(slug):
                self.new(slug)
                self.write("app.py", f"x = '{slug}'\n")
                self.write(f"{slug}.py", "y = 1\n")
                self.sh(f"{SKILLS}/agentic-code-qa/contract.py {proof}")
                until = ("--contract", slug, "--until", "commit")
                left = self.follow(*until, files="app.py")["do"][0]
                self.assertIn(f"Not committed: {slug}.py. Did this task", left)
                again = re.findall(r"`(python3 [^`]+)`, then follow", left)[0]
                self.sh(again.replace("<check with these files: result>", "once more"))
                self.follow(*until, files=f"{slug}.py")
                said = self.sh("git show --format= --name-only")
                self.assertIn(f"{slug}.py", said)

    def test_a_plan_file_is_no_change_from_before(self) -> None:
        self.write("ENVIRONMENT.md", "Python 3\n")
        self.sh("git add ENVIRONMENT.md && git commit -qm environment")
        plan = {"title": "T", "request": ["a"]}
        plan["criteria"] = [{"for": "r1", "text": "a", "check": "b"}]
        self.write("plan.json", json.dumps(plan))
        self.write("own.txt", "x\n")
        self.sh(
            f"{SKILLS}/agentic-code-qa/contract.py new task --json --from plan.json"
        )
        self.assertIn("this task: own.txt. Keep", str(self.step()["notes"]))
        # Neither of them is a forgotten part of the task after the commit.
        done = self.follow("--contract", "task", "--until", "commit")
        self.assertNotIn("Not committed", str(done))
        self.assertIn("own.txt", self.sh("git status --short"))

    def test_finished_contracts_are_removed_with_the_next_commit(self) -> None:
        self.sh("git init -q --bare -b main ../o.git && git remote add up ../o.git")
        self.new("old")
        self.change("X = 0\n")
        self.sh(f"{SKILLS}/agentic-code-qa/contract.py set old c1 passed --evidence x")
        self.sh("git add -A && git commit -qm old && git push -qu up main")
        self.sh("git checkout -q --no-track -b feature")
        self.new()
        self.change()
        self.set("c1", "passed")
        self.follow("--contract", "task", "--until", "commit", files="app.py")
        changed = self.sh("git show --format= --name-status --no-renames HEAD")
        self.assertRegex(changed, r"D\t\S+-old\.json")

    def test_the_guard_goes_on_with_the_task_of_the_last_step(self) -> None:
        guard = f"{SKILLS}/version-control-workflows/commit_guard.py"
        self.assertRegex(
            self.sh(f"{guard} record"), r"run this with .*next_step\.py\n$"
        )
        self.new()
        self.change()
        self.set("c1", "passed")
        self.step("--contract", "task", "--until", "commit", "--no-docs-sources")
        self.sh("git add -A")
        said = self.sh(f"{guard} record")
        self.assertIn("NEXT STEP: have somebody else review", said)
        self.assertIn("next_step.py --no-docs-sources --contract task", said)
        # Its own steps repeat nothing, however often the agent asks as well.
        for _ in range(2):
            self.assertNotIn("times", self.text("--contract", "task"))

    def test_a_commit_that_was_not_checked_stops_the_push(self) -> None:
        self.new()
        self.change()
        self.set("c1", "passed")
        self.sh("git add -A")
        self.approve()
        self.sh("git commit -qm unchecked")
        step = self.step("--contract", "task", "--until", "push")
        self.assertEqual(step["step"], "stop")
        self.assertIn("did not pass before this commit", step["do"][0])
        self.assertIn("Do not push", step["do"][1])
        # Section 4 asks for a review of the commit itself; after that it goes on.
        self.sh(self.commands(step)[0])
        self.assertEqual(self.step()["step"], "review")
        self.approve("changes-requested")
        fix = self.step()
        self.assertEqual(fix["step"], "fix")
        self.assertIn("a commit of its own", fix["do"][-1])
        self.change("X = 2  # fixed\n")
        self.set("c1", "passed", "seen again")
        self.assertEqual(self.step()["step"], "stage")
        self.sh("git restore .")
        self.approve()
        done = self.step("--contract", "task", "--until", "commit")
        self.assertEqual(done["step"], "done")
        self.assertIn("reviewed after the commit", done["do"][0])

    def test_changes_and_commits_after_the_checked_commit_are_named(self) -> None:
        self.sh("git init -q --bare ../o.git && git remote add up ../o.git")
        self.sh("git push -qu up main && git commit -q --allow-empty -m earlier")
        self.new()
        self.change()
        self.set("c1", "passed")
        self.sh("git add -A")
        self.approve()
        step = self.step("--contract", "task", "--until", "push")
        self.sh(self.commands(step)[0].replace("<message>", "Change"))
        step = self.step("--contract", "task")
        self.assertEqual(step["step"], "push")
        self.assertRegex(step["notes"][1], r"go with it: \w+ earlier\. Name")
        self.assertNotIn("Not committed", step["do"][0])
        self.write("app.py", "X = 3\n")
        step = self.step("--contract", "task")
        self.assertIn("Not committed: app.py. Did this task", step["do"][0])
        self.assertIn("contract.py set task c1 passed --evidence", step["do"][0])
        self.sh("git commit -qam quick")
        step = self.step("--contract", "task")
        self.assertEqual(step["step"], "push")
        self.assertIn("HEAD is a later commit that was not checked", step["do"][0])
        self.sh("git checkout -q --detach")
        self.assertIn(
            "`git push up HEAD:<branch>`", self.step("--contract", "task")["do"][-1]
        )
        self.sh("git push -q up HEAD:main")
        done = self.step("--contract", "task")
        self.assertEqual(done["step"], "done")
        self.assertIn("HEAD is a later commit", done["do"][0])

    def test_everything_that_belongs_to_the_commit_is_staged(self) -> None:
        self.new("old")
        old = self.sh("ls .prime/agent/contracts").strip()
        self.sh("git add -A && git commit -qm old")
        (self.repo / ".prime/agent/contracts" / old).unlink()
        self.change()
        (self.repo / "pkg").mkdir()
        self.new()
        self.set("c1", "passed")
        self.step("--contract", "task", "--until", "commit")
        self.assertIn(f":/.prime/agent/contracts/{old}`", self.steps[-1]["do"][1])
        command = self.commands(self.steps[-1])[0]
        self.sh(f"cd pkg && {command.replace('<files of this task>', '../app.py')}")
        self.approve()
        self.assertEqual(self.step()["step"], "commit")
        self.assertEqual(self.sh("git diff --name-only"), "")

    def test_an_environment_file_that_is_not_staged_is_named(self) -> None:
        plan = {
            "title": "T",
            "request": ["a"],
            "criteria": [{"for": "r1", "text": "x", "check": "y"}],
        }
        self.sh(
            f"{SKILLS}/agentic-code-qa/contract.py new task --from -",
            stdin=json.dumps(plan),
        )
        self.change()
        self.write("ENVIRONMENT.md", "# Environment\n\n- Target: Linux\n")
        while (step := self.step("--contract", "task", "--until", "commit"))[
            "step"
        ] == "prove":
            self.set(step["title"].partition(",")[0], "passed")
        self.sh("git add app.py .prime")
        self.approve()
        step = self.step()
        self.assertEqual(step["step"], "stage")
        self.assertIn("ENVIRONMENT.md", "\n".join(step["notes"][1:]))

    def test_checks_that_outdate_each_other_are_repeated_once(self) -> None:
        self.new("task", "one", "two")
        self.change()
        write = "import time; open('stamp.txt', 'w').write(str(time.time_ns()))"
        run = f"{SKILLS}/agentic-code-qa/contract.py run task"
        check = f"{sys.executable} -B -c {shlex.quote(write)}"
        self.write("stamp.txt", "0\n")
        self.sh("git add stamp.txt && git commit -qm stamp")
        for criterion in ("c1", "c2"):
            self.sh(f"{run} {criterion} --json -- {check} {criterion}")
        for _ in range(3):
            self.assertEqual(self.step()["step"], "repeat")
            self.sh(f"{run} --again --json")
        for _ in range(2):
            self.assertEqual(self.step()["step"], "record")
        done = self.follow()
        self.assertIn("Files changed after some checks ran", "\n".join(done["do"]))

    def test_every_outdated_check_is_repeated(self) -> None:
        self.new("task", "one", "two")
        run = f"{SKILLS}/agentic-code-qa/contract.py run task"
        check = f"{sys.executable} -B -c 'import app; assert app.X < 5'"
        for value, step in ((2, "record"), (3, "repeat"), (6, "repeat")):
            self.change(f"X = {value}\n")
            if value == 2:
                self.sh(f"{run} c1 -- {check}")
                self.sh(f"{run} c2 -- {check} two")
            self.assertEqual(self.step()["step"], step)
            if value == 3:
                self.sh(f"{run} c1 -- {check}")  # the second one is still missing
                self.assertEqual(self.step()["step"], "repeat")
                self.sh(f"{run} --again")
                self.assertEqual(self.step()["step"], "record")
        self.sh(f"{run} --again", expect=1)
        self.assertEqual(self.step()["step"], "prove")

    def test_a_task_goes_on_after_its_commit_without_naming_it(self) -> None:
        self.new()
        self.change()
        self.set("c1", "passed")
        self.sh("git add -A")
        self.approve()
        step = self.step("--contract", "task", "--until", "push")
        self.sh(self.commands(step)[0].replace("<message>", "Change"))
        step = self.step()
        self.assertEqual(step["title"], "resolve this first")
        self.assertIn("no remote", step["do"][0])
        self.assertEqual(
            self.step("--until", "commit", "--contract", "task")["step"], "done"
        )
        # That task has come to its end, so a new one starts.
        self.assertEqual(self.step()["step"], "start")

    def test_a_contract_that_was_committed_open_can_be_continued(self) -> None:
        self.new()
        self.sh("git add -A && git commit -qm wip")
        self.assertEqual(self.step("--contract", "task")["step"], "prove")
        self.set("c1", "passed")
        self.sh("git add -A && git commit -qm done")
        step = self.step("--contract", "task")
        self.assertEqual(step["step"], "done")
        self.assertIn("needs its own contract", step["notes"][0])

    def test_conflicts_come_first(self) -> None:
        self.new()
        self.sh("git checkout -qb other")
        self.write("app.py", "X = 5\n")
        self.sh("git commit -qam five && git checkout -q main")
        self.write("app.py", "X = 6\n")
        self.sh("git commit -qam six && git merge -q other", expect=1)
        self.assertIn("conflicts in app.py", self.step()["do"][0])

    def test_names_that_do_not_exist_and_broken_contracts(self) -> None:
        self.new("log-in-page")
        step = self.step("--contract", "log-in", "--until", "commit")
        self.assertEqual(step["step"], "start")
        text = "\n".join(step["do"])
        self.assertIn("contract.py new log-in --until commit --from", text)
        self.assertIn("contract.py prune", text)
        self.assertTrue(step["then"].endswith("--contract <slug> --until commit"))
        self.write(".prime/agent/contracts/2026-01-01-bad.json", "{")
        err = io.StringIO()
        with redirect_stderr(err):
            code = next_step.main(["--repo", str(self.repo), "--contract", "bad"])
        self.assertEqual(code, 1)
        self.assertIn("next_step.py: error:", err.getvalue())


class OutsideGitTests(Base):
    def test_the_last_step_has_everything(self) -> None:
        self.write("app.py", "X = 1\n")
        with mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(self.tmp)}):
            self.assertEqual(self.step()["step"], "start")
            self.new()
            self.assertEqual(self.step()["step"], "prove")
            self.sh(
                f"{SKILLS}/agentic-code-qa/contract.py set task c1 passed "
                "--evidence seen"
            )
            step = self.step()
        self.assertEqual(step["step"], "review")
        self.assertIsNone(step["then"])
        self.assertIn("counts as DONE", step["notes"][0])
        self.assertIn("goal.complete()", step["do"][-2])
        self.assertIn("Then write the final answer", step["do"][-1])
        self.assertIn("rlm.harness.create_memory(", "\n".join(step["do"]))


if __name__ == "__main__":
    unittest.main()
