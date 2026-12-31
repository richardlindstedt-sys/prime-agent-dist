#!/usr/bin/env python3
"""Tests for project_drift.py."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parent
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))

import project_drift  # noqa: E402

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
TOOLS = (
    "# Environment\n\n## Tools\n\n| Tool | Version | Install |\n| --- | --- | --- |\n"
)
CLI = """import argparse
import os

parser = argparse.ArgumentParser()
parser.add_argument("--fast", action="store_true")
parser.add_argument("--slow", action="store_true")
port = os.environ["APP_PORT"]
host = os.environ["APP_HOST"]
"""


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout


class Base(unittest.TestCase):
    def setUp(self):
        env = {k: v for k, v in os.environ.items() if k not in GIT_REDIRECTS}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve() / "repo"
        self.start()

    def start(self, files: dict[str, str] | None = None) -> None:
        """A new repository with a commit of these files."""
        shutil.rmtree(self.repo, ignore_errors=True)
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Test User")
        git(self.repo, "config", "user.email", "test@example.invalid")
        git(self.repo, "config", "commit.gpgsign", "false")
        # A newer Git maintains a repository in the background after a commit, which
        # writes files while a test compares them.
        git(self.repo, "config", "maintenance.auto", "false")
        git(self.repo, "config", "gc.auto", "0")
        if files is not None:
            self.write(files)
            self.commit()

    def write(self, files: dict[str, str]) -> None:
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def commit(self) -> None:
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "Work")

    def edit(self, name: str, old: str, new: str) -> None:
        path = self.repo / name
        text = path.read_text(encoding="utf-8")
        self.assertIn(old, text)
        path.write_text(text.replace(old, new), encoding="utf-8")

    def gaps(self, before=None, staged=False):
        return project_drift.gaps(self.repo, staged, before)

    def named(self, staged=False) -> list[tuple[str, str]]:
        """The documents and names of the findings about documentation."""
        return sorted((words[0], words[1]) for _, words in self.gaps(None, staged))

    def assert_named(self, *expected: tuple[str, str]) -> None:
        """The same in the worktree and, after `git add`, in the index."""
        self.assertEqual(self.named(), sorted(expected))
        git(self.repo, "add", "-A")
        self.assertEqual(self.named(staged=True), sorted(expected))


class PathTests(Base):
    def test_a_removed_file_is_found_however_a_document_names_it(self):
        ways = {
            "link.md": "See [the tool](../tools/run.py#L3).\n",
            "root.md": "See [the tool](/tools/run.py).\n",
            "label.md": "See [the tool][1].\n\n[1]: ../tools/run.py\n",
            "code.md": "Start `python3 tools/run.py now`.\n",
            "line.md": "It is in `tools/run.py:12`.\n",
            "block.md": "Start it:\n\n```sh\n./tools/run.py --help\n```\n",
            "text.rst": "Start it::\n\n    python3 tools/run.py\n",
            "include.rst": ".. literalinclude:: ../tools/run.py\n",
            "text.adoc": "----\npython3 tools/run.py\n----\n",
            "page.adoc": "See link:../tools/run.py[the tool].\n",
        }
        docs = {f"docs/{name}": text for name, text in ways.items()}
        self.start({"tools/run.py": "print(1)\n", "main.py": "x = 1\n", **docs})
        self.assert_named()
        (self.repo / "tools/run.py").unlink()
        self.assert_named(*((name, "tools/run.py") for name in docs))

    def test_the_message_says_where_what_and_what_to_do(self):
        text = "# Use\n\nStart `tools/run.py`.\n\nOr:\n\n[it](tools/run.py)\n"
        self.start({"tools/run.py": "print(1)\n" * 9, "README.md": text})
        git(self.repo, "mv", "tools/run.py", "tools/start.py")
        ((message, words),) = self.gaps(None, True)
        self.assertEqual(
            message,
            "README.md:3, 7 still names tools/run.py, which this change removed (now "
            "tools/start.py): correct it, or close a criterion whose evidence names "
            "both and the reason",
        )
        self.assertEqual(words, ["README.md", "tools/run.py"])

    def test_a_document_from_elsewhere_is_not_corrected(self):
        own, installed = "docs/use.md", ".prime/agent/skills/forms/SKILL.md"
        text = "Start `tools/run.py`.\n"
        files = {installed: {"sha256": hashlib.sha256(text.encode()).hexdigest()}}
        self.start(
            {
                "tools/run.py": "",
                own: text,
                installed: text,
                ".prime/agent/project-sources.json": json.dumps({"files": files}),
            }
        )
        (self.repo / "tools/run.py").unlink()
        self.assert_named((own, "tools/run.py"))

    def test_a_document_with_many_places_shows_five(self):
        self.start({"tools/run.py": "", "README.md": "`tools/run.py`\n\n" * 8})
        (self.repo / "tools/run.py").unlink()
        ((message, _),) = self.gaps()
        self.assertIn("README.md:1, 3, 5, 7, 9 and 3 more still names", message)

    def test_a_folder_with_its_new_name(self):
        self.start(
            {
                "src/old/a.py": "a = 1\n" * 9,
                "src/old/b.py": "b = 2\n" * 9,
                "docs/map.md": "- `src/old/`: the parts\n- [src](../src)\n",
            }
        )
        git(self.repo, "mv", "src/old", "src/new")
        ((message, words),) = self.gaps(None, True)
        self.assertEqual(words, ["docs/map.md", "src/old"])
        self.assertIn("(now src/new)", message)

    def test_a_removed_document_is_found_with_and_without_suffix(self):
        self.start(
            {
                "docs/setup.md": "# Setup\n",
                "docs/index.md": "[a](setup.md) and [b](setup)\n",
                "README.md": "Read [this](docs/setup.md).\n",
            }
        )
        (self.repo / "docs/setup.md").unlink()
        self.assert_named(
            ("README.md", "docs/setup.md"), ("docs/index.md", "docs/setup.md")
        )

    def test_what_the_change_corrected_or_wrote_itself_is_fine(self):
        self.start({"tools/run.py": "", "README.md": "A\n\nStart `tools/run.py`.\n"})
        (self.repo / "tools/run.py").unlink()
        self.assert_named(("README.md", "tools/run.py"))
        self.write({"README.md": "A\n\nThere is nothing instead of `tools/run.py`.\n"})
        self.assert_named()

    def test_a_name_without_a_folder_counts_only_beside_the_document(self):
        self.start(
            {
                "setup.py": "",
                "README.md": "Run `python3 setup.py`.\n",
                "docs/packages.md": "Your project needs a `setup.py`.\n",
                "docs/links.md": "Read [it](../setup.py).\n",
            }
        )
        (self.repo / "setup.py").unlink()
        self.assert_named(("README.md", "setup.py"), ("docs/links.md", "setup.py"))

    def test_a_file_that_is_still_there_or_ignored_is_not_gone(self):
        self.start(
            {
                "local.json": "{}\n",
                "dist/app.js": "x\n",
                "README.md": "Copy `local.json` and `dist/app.js` to the server.\n",
            }
        )
        git(self.repo, "rm", "-q", "--cached", "local.json", "dist/app.js")
        self.write({".gitignore": "local.json\ndist/\n"})
        shutil.rmtree(self.repo / "dist")
        self.assertEqual(self.named(), [])
        self.assertEqual(self.named(staged=True), [])

    def test_other_files_and_addresses_do_not_count(self):
        text = (
            "See <https://example.com/tools/run.py>, `~/tools/run.py`, `/tools/run.py`,"
            " `$HOME/tools/run.py`, `other/tools/run.py` and `tools/run.pyc`.\n"
        )
        self.start({"tools/run.py": "", "README.md": text})
        (self.repo / "tools/run.py").unlink()
        self.assert_named()


class HistoryTests(Base):
    def test_documents_about_the_past_and_of_others_are_left_out(self):
        text = "Start `tools/run.py`.\n"
        names = (
            "CHANGELOG.md",
            "TASKS.md",
            "UPGRADING.md",
            "docs/adr/0001-tools.md",
            "docs/releases/1.0.md",
            "docs/release-notes-2.md",
            "docs/2024-01-02-report.md",
            "docs/migration.md",
            "tests/README.md",
            "examples/README.md",
            "vendor/lib/README.md",
        )
        kept = ("docs/testing/tools.md", "docs/changing-code.md", "README")
        self.start({"tools/run.py": "", **dict.fromkeys((*names, *kept), text)})
        (self.repo / "tools/run.py").unlink()
        self.assert_named(*((name, "tools/run.py") for name in kept))

    def test_only_the_part_about_something_old_is_left_out(self):
        self.start(
            {
                "tools/run.py": "",
                "docs/a.md": "Since 2.0 `tools/run.py`\nis no longer needed.\n",
                "docs/b.md": "# Use\n\n## Migrating from 1.x\n\nDrop `tools/run.py`.\n",
                "docs/c.md": "- Deprecated:\n  - `tools/run.py`\n",
                "docs/d.md": "- The old way was removed.\n- Start `tools/run.py`.\n",
                "docs/e.md": "The old way was removed.\n\nStart `tools/run.py`.\n",
                "docs/f.md": "# Changelog\n\n1\n\n# Use\n\nStart `tools/run.py`.\n",
            }
        )
        (self.repo / "tools/run.py").unlink()
        self.assert_named(*((f"docs/{name}.md", "tools/run.py") for name in "def"))


class NameTests(Base):
    def cli(self, documents: dict[str, str], **more: str) -> None:
        others = {name.replace("__", "/") + ".py": text for name, text in more.items()}
        self.start({"tool/cli.py": CLI, **others, **documents})

    def remove(self, *lines: str) -> None:
        for line in lines:
            (text,) = (row for row in CLI.splitlines(True) if line in row)
            self.edit("tool/cli.py", text, "")

    def test_an_option_of_the_project(self):
        self.cli(
            {
                "docs/a.md": "Start `python3 tool/cli.py --fast`.\n",
                "docs/b.md": "- `--fast`: skips a part\n",
                "docs/c.md": "```\n$ tool --slow \\\n    --fast\n```\n",
                "docs/d.md": "Use --fast for less work.\n",
                "docs/e.md": "Build it with `cargo build --fast`, then `tool --slow`.\n",
                "docs/f.md": "Use `--faster`.\n",
            }
        )
        self.remove("--fast")
        self.assert_named(*((f"docs/{name}.md", "--fast") for name in "abcd"))
        self.assertIn("still names the option --fast,", self.gaps()[0][0])

    def test_an_option_that_other_code_still_has(self):
        for code in (
            'parser.add_argument("--fast")\n',
            'options.add("fast")\n',
            "run(noFast=1)\nrun('--no-fast')\n",
        ):
            with self.subTest(code=code):
                self.cli({"README.md": "Use `--fast`.\n"}, tool__more=code)
                self.remove("--fast")
                self.assert_named()

    def test_options_of_other_languages(self):
        for name, line in (
            ("src/main.rs", '    #[arg(long = "fast")]\n'),
            ("src/args.rs", '    .long("fast")\n'),
            ("cmd/main.go", 'var fast = flag.Bool("fast", false, "")\n'),
            ("cmd/root.go", '    c.Flags().BoolVarP(&fast, "fast", "f", false, "")\n'),
            ("bin/start", "    -f|--fast) fast=1 ;;\n"),
            ("cli.js", "program.option('-f, --fast', 'less work')\n"),
            ("src/Command.php", "    ->addOption('fast', null)\n"),
        ):
            with self.subTest(name=name):
                self.start({name: f"a\n{line}b\n", "README.md": "Use `--fast`.\n"})
                self.edit(name, line, "")
                self.assert_named(("README.md", "--fast"))

    def test_a_call_of_another_program_defines_no_option(self):
        self.start(
            {
                "scripts/build.sh": "cargo build --release\nnpm run x -- --fast\n",
                "README.md": "Use `--release` or `--fast`.\n",
            }
        )
        self.write({"scripts/build.sh": "make\n"})
        self.assert_named()

    def test_a_setting(self):
        self.cli({"README.md": "Set `APP_PORT`, `APP_HOST` and MY_APP_PORT.\n"})
        self.remove("APP_PORT")
        self.assert_named(("README.md", "APP_PORT"))
        self.assertIn("still names the setting APP_PORT,", self.gaps()[0][0])

    def test_a_setting_that_other_code_still_has(self):
        for code in (
            'port = env("APP_PORT")\n',
            'port = env(prefix + "PORT")\n',
            "class Settings(BaseSettings):\n    app_port: int = 80\n",
        ):
            with self.subTest(code=code):
                self.cli({"README.md": "Set `APP_PORT`.\n"}, tool__more=code)
                self.remove("APP_PORT")
                self.assert_named()

    def test_a_contract_that_quotes_a_setting_does_not_keep_it(self):
        self.cli({"README.md": "Set `APP_PORT`.\n"})
        self.write({".prime/agent/contracts/a.json": '{"text": "Remove APP_PORT"}\n'})
        self.remove("APP_PORT")
        self.assert_named(("README.md", "APP_PORT"))

    def test_settings_of_other_programs(self):
        self.start(
            {
                "app.py": 'a = env("NO_COLOR") or env("PIP_INDEX_URL")\n',
                "Makefile": "GO_FLAGS = -x\n",
                ".github/workflows/ci.yml": "env:\n  CACHE_DIR: x\n",
                "tests/test_app.py": 'TEST_MODE = "a"\n',
                "README.md": "NO_COLOR, PIP_INDEX_URL, GO_FLAGS, CACHE_DIR, TEST_MODE\n",
            }
        )
        for name in ("app.py", "Makefile", "tests/test_app.py"):
            self.write({name: "a = 1\n"})
        self.write({".github/workflows/ci.yml": "on: push\n"})
        self.assert_named()

    def test_commands(self):
        self.start(
            {
                "Makefile": "all: lint\n\nlint:\n\tx\n\nother:\n\ty\n",
                "justfile": "lint:\n    x\n\n@build name='a':\n    y\n",
                "package.json": '{"scripts": {\n  "lint": "x",\n  "test": "y"\n}}\n',
                "docs/a.md": "Run `make lint` and `make other`.\n",
                "docs/b.md": "```\njust lint\njust build\n```\n",
                "docs/c.md": "Run `npm run lint`, `npm test` or `pnpm lint`.\n",
                "docs/d.md": "We make lint easy, and just lint.\n",
            }
        )
        self.edit("Makefile", "all: lint\n\nlint:\n\tx\n", "all: other\n")
        self.edit("justfile", "lint:\n    x\n", "")
        self.edit("package.json", '  "lint": "x",\n', "")
        self.assert_named(
            ("docs/a.md", "lint"), ("docs/b.md", "lint"), ("docs/c.md", "lint")
        )
        kinds = "".join(message for message, _ in self.gaps())
        for kind in ("make target", "just recipe", "package.json script"):
            self.assertIn(f"still names the {kind} lint,", kinds)

    def test_a_command_that_another_rule_or_file_still_has(self):
        for name, text in (
            ("sub.mk", "lint: x\n"),
            ("rules.mk", "li%:\n\tx\n"),
            ("more.mk", "$(TARGETS): x\n"),
        ):
            with self.subTest(text=text):
                self.start(
                    {"Makefile": "lint:\n\tx\n", name: text, "README.md": "`make lint`"}
                )
                self.write({"Makefile": "all:\n\tx\n"})
                self.assert_named()


class NeedTests(Base):
    def test_a_new_language_needs_its_checks(self):
        settings = "[project]\nname = 'a'\n\n[tool.ruff]\n"
        self.start({"app.py": "x = 1\n", "pyproject.toml": settings})
        before = project_drift.snapshot(self.repo)
        self.assertEqual(self.gaps(before), [])
        self.write({"go.mod": "module a\n", "main.go": "package main\n"})
        found = {words[0]: message for message, words in self.gaps(before)}
        self.assertIn("linter for Go", found)
        self.assertNotIn("linter for Python", found)
        self.assertEqual(
            found["linter for Go"],
            "linter for Go: the project lacks it since this change. Add it and let the "
            "project's check command run it. After a no from the user, add to "
            "ENVIRONMENT.md: Not wanted: linter for Go. Nobody can answer? Close a "
            "criterion whose evidence names it and the reason",
        )
        # What is not staged does not count for a commit.
        self.assertEqual(self.gaps(before, staged=True), [])
        git(self.repo, "add", "-A")
        self.assertEqual({w[0] for _, w in self.gaps(before, True)}, found.keys())
        wanted = "".join(f"Not wanted: {name}\n\n" for name in found)
        self.write({"ENVIRONMENT.md": f"# Environment\n\n{wanted}"})
        self.assertEqual(self.gaps(before), [])

    def test_an_older_before_state_asks_nothing_since_this_change(self):
        settings = "[project]\nname = 'a'\n\n[tool.ruff]\n"
        self.start({"app.py": "x = 1\n", "pyproject.toml": settings})
        before = project_drift.snapshot(self.repo)
        # A task that began before the update of this setup noted less.
        older = {key: value for key, value in before.items() if key != "version"}
        text = ("whitespace check", "link check")
        older["missing_checks"] = [n for n in before["missing_checks"] if n not in text]
        self.write({"app.py": "x = 2\n", "README.md": "# A\n"})
        self.assertEqual(self.gaps(older), [])
        self.assertEqual([words[0] for _, words in self.gaps(before)], ["link check"])

    def test_setup_documents_ask_no_link_check_since_this_change(self):
        self.start({"adder.py": "def add(a, b):\n    return a + b\n"})
        before = project_drift.snapshot(self.repo)
        # The first task writes what this setup asks for, and no document of its own.
        setup = {"ENVIRONMENT.md": "# Environment\n", "AGENTS.md": "Read it.\n"}
        self.write({"adder.py": "def add(a, b):\n    return b + a\n", **setup})
        self.assertEqual(self.gaps(before), [])
        self.write({"README.md": "# Adder\n"})
        self.assertEqual([words[0] for _, words in self.gaps(before)], ["link check"])

    def test_only_a_new_project_or_one_with_a_linter_needs_more_checks(self):
        go = {"go.mod": "module a\n", "main.go": "package main\n"}
        python = {"app.py": "x = 1\n", "ruff.toml": ""}
        declined = {"ENVIRONMENT.md": "Not wanted: linter for Python (no)\n"}
        for files, needed in (
            (None, True),
            ({"README.md": "# A\n", "LICENSE": "x\n", ".github/a.yml": ""}, True),
            (python, True),
            ({"docs/a.md": "# A\n", "package.json": "{}\n"}, True),
            ({"main.tf": ""}, False),
            ({"app.py": "x = 1\n", "test_app.py": ""}, False),
            ({"app.py": "x = 1\n", **declined}, False),
        ):
            with self.subTest(files=files):
                self.start(files)
                before = project_drift.snapshot(self.repo)
                self.write(go)
                new = project_drift.new_project(self.repo, False, before, None)
                self.assertEqual(new is not None, needed and files != python)
                named = {words[0] for _, words in [*(new or []), *self.gaps(before)]}
                self.assertEqual("linter for Go" in named, needed)
                self.assertEqual("vulnerability scan" in named, needed)

    def test_the_security_scans_come_with_their_command(self):
        self.start({"app.py": "x = 1\n", "ruff.toml": ""})
        before = project_drift.snapshot(self.repo)
        self.write({"requirements.txt": "flask==3\n"})
        self.write({"app.py": "x = 2\n"})
        found = {words[0]: message for message, words in self.gaps(before)}
        self.assertIn(
            "supply_chain.py setup` adds it. After", found["vulnerability scan"]
        )

    def test_a_package_can_bring_an_interface(self):
        page = "<html><body><p>{{ text }}</p></body></html>\n"
        self.start({"a.py": "x = 1\n", "ruff.toml": "", "templates/a.html": page})
        before = project_drift.snapshot(self.repo)
        self.write({"requirements.txt": "flask==3\n"})
        self.assertIn(["browser test"], [words for _, words in self.gaps(before)])

    def test_a_check_that_the_change_takes_away(self):
        check = {"scripts/check": "#!/bin/sh\nruff check .\n"}
        self.start({"app.py": "x = 1\n", **check})
        before = project_drift.snapshot(self.repo)
        self.assertNotIn("linter for Python", before["missing_checks"])
        self.write({"scripts/check": "#!/bin/sh\ntrue\n"})
        self.assertIn(["linter for Python"], [words for _, words in self.gaps(before)])
        # Also in a project that has no linter.
        test = "def test_app():\n    pass\n"
        self.start({"app.py": "x = 1\n", "test_app.py": test, "a.yml": "gitleaks\n"})
        before = project_drift.snapshot(self.repo)
        (self.repo / "test_app.py").unlink()
        self.assertEqual([words for _, words in self.gaps(before)], [["tests"]])

    def test_a_tool_of_a_new_manifest_belongs_in_the_tools_table(self):
        files = {"app.py": "x = 1\n", "ENVIRONMENT.md": f"{TOOLS}| git | any | x |\n"}
        self.start(files)
        before = project_drift.snapshot(self.repo)
        self.write({"go.mod": "module a\n"})
        found = {tuple(words): message for message, words in self.gaps(before)}
        self.assertIn(
            "go.mod needs go, which the Tools table of ENVIRONMENT.md does not list",
            found["Tools table", "go"],
        )
        self.edit("ENVIRONMENT.md", "| git |", "| go | n/a | x |\n| git |")
        self.assertNotIn(["Tools table", "go"], [w for _, w in self.gaps(before)])
        (self.repo / "ENVIRONMENT.md").unlink()  # no table, so nobody keeps one
        self.assertNotIn(["Tools table", "go"], [w for _, w in self.gaps(before)])

    def test_without_a_fitting_snapshot_only_the_documents_count(self):
        files = {"app.py": "x = 1\n", "a.py": "", "README.md": "`./a.py`\n"}
        self.start({**files, "ruff.toml": ""})
        before = project_drift.snapshot(self.repo)
        self.write({"go.mod": "module a\n", "main.go": "package main\n"})
        (self.repo / "a.py").unlink()
        self.assertGreater(len(self.gaps(before)), 1)
        for other in (None, {}, {"languages": {"Python": 1}}):
            self.assertEqual([w for _, w in self.gaps(other)], [["README.md", "a.py"]])

    def test_the_snapshot_survives_json(self):
        self.start({"app.py": "x = 1\n", "package.json": "{}\n", "yarn.lock": ""})
        before = project_drift.snapshot(self.repo)
        self.assertEqual(json.loads(json.dumps(before)), before)
        self.assertEqual(self.gaps(json.loads(json.dumps(before))), [])


class NewProjectTests(Base):
    """What a project gets from its start."""

    GO = {"go.mod": "module a\n", "main.go": "package main\n"}
    PIPELINE = ["scripts/check", ".githooks/pre-push", "ENVIRONMENT.md"]

    def lacks(self, before=None, staged=False, begun=None) -> dict[str, str] | None:
        found = project_drift.new_project(self.repo, staged, before, begun)
        return None if found is None else {words[0]: text for text, words in found}

    def test_it_is_new_until_the_task_ends(self):
        scaffold = {"SPEC.md": "# A\n", "plan.json": "{}", "package.json": "{}\n"}
        scaffold["vite.config.ts"] = ""
        for name, files in (("no commit", None), ("a scaffold", scaffold)):
            # Only a project with a document is asked for a check of its links.
            text = ["whitespace check", "link check"][: 1 + bool(files)]
            checks = [
                "linter for Go",
                "tests",
                *text,
                "secret scan",
                "vulnerability scan",
            ]
            with self.subTest(name):
                self.start(files)
                before = project_drift.snapshot(self.repo)
                self.assertTrue(before["new"])
                self.assertIsNone(self.lacks(before))  # no code, nothing to check
                self.write(self.GO)
                self.assertEqual(list(self.lacks(before)), [*checks, *self.PIPELINE])
                self.assertEqual(self.lacks(None).keys(), self.lacks(before).keys())
                # Code that came before the contract, and a commit in between.
                self.assertTrue(project_drift.snapshot(self.repo)["new"])
                self.commit()
                self.assertEqual(list(self.lacks(before)), [*checks, *self.PIPELINE])
                self.assertIsNone(self.lacks(project_drift.snapshot(self.repo)))
                self.assertIsNone(self.lacks(None))
                # `gaps` does not name the same again.
                self.write({"b.go": "package main\n"})
                self.assertEqual(self.gaps(before), [])

    def commit_at(self, files: dict[str, str], message: str, days_ago: int = 0) -> None:
        self.write(files)
        git(self.repo, "add", "-A")
        date = f"@{int(time.time()) - days_ago * 24 * 60 * 60} +0000"
        with mock.patch.dict(os.environ, {"GIT_COMMITTER_DATE": date}):
            git(self.repo, "commit", "-q", "-m", message)

    def test_the_first_commit_of_a_scaffold_command_keeps_it_new(self):
        app = {"package.json": '{"dependencies": {"next": "16"}}\n'}
        app["app/page.tsx"] = "export default function Page() { return null }\n"
        cases = [
            ("Initial commit from Create Next App", 0, app, True),
            ("Initial commit from Create Next App", 2, app, False),  # its own history
            ("Initial commit", 0, {**app, "scripts/check": "#!/bin/sh\n"}, False),
            ("Add adder", 0, {"adder.py": "def add(a, b): ...\n"}, False),
            ("Plan", 0, {"SPEC.md": "# Shop\n", "plan.json": "{}"}, True),
            ("Start", 400, {"README.md": "# A\n", "LICENSE": "MIT\n"}, True),
        ]
        for message, days, files, new in cases:
            with self.subTest(message=message, days=days):
                self.start()
                self.commit_at(files, message, days)
                self.assertIs(project_drift.is_new(self.repo), new)
        self.start()
        self.commit_at(app, "Initial commit", 0)
        self.commit_at({"app/b.tsx": "export {}\n"}, "Initial commit", 0)
        self.assertFalse(project_drift.is_new(self.repo))

    def test_old_code_without_a_commit_of_it_is_an_existing_project(self):
        code = {"app/calc.py": "def add(a, b):\n    return a + b\n"}
        code["pyproject.toml"] = '[project]\nname = "calc"\n'
        old = time.time() - 30 * 24 * 60 * 60
        # Copied into a repository whose first commit is 10 days old.
        self.start()
        self.commit_at({"README.md": "# calc\n"}, "Initial commit", 10)
        self.write(code)
        # What npm installs carries old dates and is no code of the project.
        self.write({"node_modules/a/index.js": "module.exports = 1\n"})
        os.utime(self.repo / "node_modules/a/index.js", (0, 0))
        self.assertTrue(project_drift.is_new(self.repo))  # written just now
        os.utime(self.repo / "app/calc.py", (old, old))
        self.assertFalse(project_drift.is_new(self.repo))
        # In a repository without a commit that is older than a day.
        self.start()
        self.write(code)
        os.utime(self.repo / "app/calc.py", (old, old))
        for name in ("description", "HEAD", "config"):
            if (self.repo / ".git" / name).exists():
                os.utime(self.repo / ".git" / name, (old, old))
        self.assertFalse(project_drift.is_new(self.repo))

    def test_a_template_with_old_times_in_a_new_repository_is_new(self):
        # create-astro unpacks its template with the times of the archive.
        self.start()
        self.write({"src/pages/index.astro": "---\n---\n", "src/env.ts": "export {}\n"})
        old = time.time() - 13 * 24 * 60 * 60
        for name in ("src/pages/index.astro", "src/env.ts"):
            os.utime(self.repo / name, (old, old))
        self.assertTrue(project_drift.is_new(self.repo))

    def test_pages_and_documents_with_a_history_are_an_existing_project(self):
        site = {"index.html": "<h1>A</h1>\n", "css/site.css": "h1 {}\n"}
        documents = {"README.md": "# Runbooks\n", "runbooks/oncall.md": "# On call\n"}
        documents["alerts.yaml"] = "a: 1\n"
        for files in (site, documents):
            with self.subTest(next(iter(files))):
                self.start()
                for number, (name, text) in enumerate(files.items()):
                    self.commit_at({name: text}, f"Part {number}", 0)
                self.assertFalse(project_drift.is_new(self.repo))
                self.assertIsNone(self.lacks(project_drift.snapshot(self.repo)))
                self.write({"menu.js": "export const a = 1\n"})
                self.assertIsNone(self.lacks(project_drift.snapshot(self.repo)))

    def test_the_messages_name_the_command_that_repairs(self):
        self.write({**self.GO, "ENVIRONMENT.md": f"{TOOLS}| git | any | x |\n"})
        found = self.lacks()
        self.assertEqual(
            found["linter for Go"],
            "linter for Go: no check runs one; `python3 ~/.prime/agent/skills/"
            "delivery-pipeline/pipeline.py setup` sets it up",
        )
        self.assertIn("supply_chain.py setup` adds it", found["secret scan"])
        self.assertIn("pipeline.py setup` writes it", found[".githooks/pre-push"])
        self.assertIn("go.mod needs go, which the Tools table", found["Tools table"])
        self.write(
            {"ENVIRONMENT.md": "Not wanted: linter for Go, tests, scripts/check\n"}
        )
        self.assertEqual(
            found["whitespace check"],
            "whitespace check: no check runs one; `python3 ~/.prime/agent/skills/"
            "delivery-pipeline/pipeline.py setup` sets it up",
        )
        left = ["whitespace check", "secret scan", "vulnerability scan"]
        self.assertEqual(list(self.lacks()), [*left, ".githooks/pre-push"])

    def test_setup_is_named_only_for_a_language_that_it_knows(self):
        self.write({"check_links.rb": "puts 'links'\n"})
        found = self.lacks()
        self.assertIn("knows no tool for Ruby: add one", found["linter for Ruby"])
        self.assertNotIn("sets it up", found["linter for Ruby"])

    def test_only_what_is_staged_counts_for_a_commit(self):
        self.write(self.GO)
        self.assertIsNone(self.lacks(staged=True))
        git(self.repo, "add", "main.go")
        self.assertNotIn("vulnerability scan", self.lacks(staged=True))
        self.assertIn("linter for Go", self.lacks(staged=True))

    def test_without_git(self):
        shutil.rmtree(self.repo / ".git")
        self.write(self.GO)
        now = os.stat(self.repo / "main.go").st_mtime
        checks = ["linter for Go", "tests", "whitespace check", "secret scan"]
        found = self.lacks(begun=now)
        self.assertEqual(
            list(found),
            ["Git", *checks, "vulnerability scan", "scripts/check", "ENVIRONMENT.md"],
        )
        self.assertIn("needs no question for that: run `git init`.", found["Git"])
        self.write({"ENVIRONMENT.md": "Not wanted: Git\n"})
        left = ["linter for Go", "tests", "whitespace check", "scripts/check"]
        self.assertEqual(list(self.lacks(begun=now)), left)
        # An old folder with programs is no new project.
        self.write({"old.go": "package main\n"})
        os.utime(self.repo / "old.go", (now, now - 3 * 24 * 60 * 60))
        self.assertIsNone(self.lacks(begun=now))
        self.assertIsNone(self.lacks())


class WeakenedTests(Base):
    def test_the_places_where_a_check_can_be_weaker_now(self):
        self.start(
            {
                "tests/test_a.py": "def test_a():\n    pass\n",
                "tests/test_b.py": "x = 1\n",
                "src/a.ts": "a\n",
                "ruff.toml": "",
                "tsconfig.json": "{}\n",
                "pyproject.toml": "[tool.mypy]\n",
                "README.md": "a\n",
            }
        )
        (self.repo / "tests/test_b.py").unlink()
        (self.repo / "ruff.toml").unlink()
        self.write(
            {
                "tests/test_a.py": "@pytest.mark.skip\ndef test_a():\n    model.fit(1)\n",
                "test/a.test.ts": "it('a', b)\nit.only('b', c)\n",
                "src/a.ts": "// @ts-ignore\na\nskip.only()\n// eslint-disable-next-line x\n",
                "src/b.py": "import os  # noqa: F401\nx = 1  # type: ignore[assignment]\n",
                "src/c.go": "f() //nolint\n",
                "src/d.rs": "#[allow(dead_code)]\nfn a() {}\n",
                "tsconfig.json": '{"strict": false}\n',
                "pyproject.toml": "[tool.mypy]\nignore_errors = true\n",
                "README.md": "`# noqa` and it.skip\n",
                "scripts/supply_chain.py": "x = 1  # noqa\n",
                "biome.json": "{}\n",
            }
        )
        git(self.repo, "add", "-A")
        tree = git(self.repo, "write-tree").strip()
        self.assertEqual(
            sorted(project_drift.weakened(self.repo, "HEAD", tree)),
            [
                "pyproject.toml:2 ignore_errors",
                "ruff.toml is gone",
                "src/a.ts:1 @ts-ignore",
                "src/a.ts:4 eslint-disable-next-line",
                "src/b.py:1 # noqa",
                "src/b.py:2 type: ignore[assignment]",
                "src/c.go:1 nolint",
                "src/d.rs:1 #[allow(",
                "test/a.test.ts:2 it.only",
                "tests/test_a.py:1 pytest.mark.skip",
                "tests/test_b.py is gone",
                "tsconfig.json changed",
            ],
        )
        self.commit()
        self.write({"src/a.ts": "a\n", "tests/test_c.py": "x = 1\n"})
        git(self.repo, "mv", "tests/test_a.py", "tests/test_d.py")
        git(self.repo, "add", "-A")
        tree = git(self.repo, "write-tree").strip()
        self.assertEqual(project_drift.weakened(self.repo, "HEAD", tree), [])

    def test_what_setup_writes_is_no_weaker_check(self):
        self.start({"app.py": "x = 1\n"})
        self.write({"scripts/check": "#!/bin/sh\nruff check .\n"})
        (self.repo / "scripts/check").chmod(0o755)
        self.commit()
        scan = project_drift.runpy.run_path(str(project_drift.SCAN_SCRIPT))
        hook = scan["_chain"]()["HOOK"].replace(
            "CHECK", scan["check_command"](self.repo)[0]
        )
        self.write(
            {
                ".githooks/pre-push": hook,
                "uv.lock": 'exclude-newer = "2026-12-25T00:00:00Z"\n',
                "pyproject.toml": '[tool.ruff]\nextend-exclude = ["scripts/supply_chain.py"]\n'
                '[tool.uv]\nexclude-newer = "3 days"\n[tool.mypy]\nexclude = ["gen"]\n'
                '[tool.ruff.lint]\nignore = ["S603", "S607"]\n',
                "package.json": '{\n  "allowScripts": {\n    "esbuild": false\n  }\n}\n',
                ".npmrc": "strict-allow-scripts=true\n",
            }
        )
        git(self.repo, "add", "-A")
        tree = git(self.repo, "write-tree").strip()
        found = project_drift.weakened(self.repo, "HEAD", tree)
        self.assertEqual(found, ["pyproject.toml:6 exclude"])
        # In a file that was there before, a line of setup is judged too, and so is
        # an install script that is allowed.
        self.write({"pyproject.toml": "[tool.pylint]\n", "package.json": "{}\n"})
        self.commit()
        self.write(
            {
                "pyproject.toml": '[tool.pylint]\nignore = ["S603", "S607"]\n',
                "package.json": '{\n  "allowScripts": {\n    "esbuild": true\n  }\n}\n',
            }
        )
        git(self.repo, "add", "-A")
        tree = git(self.repo, "write-tree").strip()
        found = project_drift.weakened(self.repo, "HEAD", tree)
        self.assertIn("pyproject.toml:2 ignore", found)
        self.assertIn('package.json:2 "allowScripts"', found)
        # A hook that is no longer the one of setup is judged.
        self.write({".githooks/pre-push": f"{hook}# shellcheck disable=SC2086\n"})
        git(self.repo, "add", "-A")
        tree = git(self.repo, "write-tree").strip()
        self.assertIn(
            ".githooks/pre-push",
            " ".join(project_drift.weakened(self.repo, "HEAD", tree)),
        )


class LeftoverTests(Base):
    def leftovers(self, before) -> list[list[str]]:
        """The words of the findings about what is gone, not about new needs."""
        found = [w for m, w in self.gaps(before) if "removed" in m or "still" in m]
        git(self.repo, "add", "-A")
        staged = [
            w for m, w in self.gaps(before, True) if "removed" in m or "still" in m
        ]
        self.assertEqual(found, staged)
        return found

    def test_a_language_that_is_gone(self):
        self.start(
            {
                "main.go": "package main\n",
                "go.mod": "module a\n",
                "tool.py": "x = 1\n",
                "pyproject.toml": "[project]\nname = 'a'\n",
                "uv.lock": "",
                "scripts/check": "#!/bin/sh\n# ruff was here\nruff check .\nuv sync\n"
                "ruff format .\ngo vet ./...\n./truffle\n",
                ".github/workflows/ci.yml": "steps:\n  - run: uv sync\n  - run: x\n",
                "README.md": "We like ruff.\n",
                "ENVIRONMENT.md": f"{TOOLS}| go | 1 | x |\n| uv | 1 | x |\n",
            }
        )
        before = project_drift.snapshot(self.repo)
        for name in ("tool.py", "pyproject.toml", "uv.lock"):
            (self.repo / name).unlink()
        found = {tuple(words): message for message, words in self.gaps(before)}
        self.assertEqual(
            found["scripts/check", "ruff"],
            "scripts/check:3, 5 still has ruff, but this change removed Python: take it "
            "out, or close a criterion whose evidence names both and the reason",
        )
        self.assertIn(("scripts/check", "uv sync"), found)
        self.assertIn((".github/workflows/ci.yml", "uv sync"), found)
        # The row of the table waits until no script uses the tool.
        self.assertNotIn(("Tools table", "uv"), found)
        self.write({"scripts/check": "#!/bin/sh\ngo vet ./...\n"})
        self.write({".github/workflows/ci.yml": "steps:\n  - run: x\n"})
        self.assertEqual(self.leftovers(before), [["Tools table", "uv"]])
        ((message, _),) = [i for i in self.gaps(before) if i[1][0] == "Tools table"]
        self.assertIn("ENVIRONMENT.md still lists uv, which only", message)
        self.edit("ENVIRONMENT.md", "| uv | 1 |", "| uv | n/a |")
        self.assertEqual(self.leftovers(before), [])

    def test_a_language_that_still_has_a_script_is_not_gone(self):
        self.start(
            {
                "main.go": "package main\n",
                "tool.py": "x = 1\n",
                "scripts/check": "#!/usr/bin/env python3\nrun('ruff check .')\n",
            }
        )
        before = project_drift.snapshot(self.repo)
        (self.repo / "tool.py").unlink()
        self.assertEqual(self.leftovers(before), [])

    def test_a_language_whose_settings_stay(self):
        files = {"js/a.js": "x\n", "js/b.ts": "x\n", "package.json": '{"name": "a"}\n'}
        files |= {"tool.py": "x = 1\n", "eslint.config.js": "x\n", "ruff.toml": ""}
        self.start({**files, "scripts/check": "ruff check .\nnpm run lint\n"})
        before = project_drift.snapshot(self.repo)
        (self.repo / "js/a.js").unlink()
        self.assertEqual(self.leftovers(before), [])  # there is another one
        (self.repo / "js/b.ts").unlink()
        expected = [["eslint.config.js", "JavaScript/TypeScript"]]
        self.assertEqual(self.leftovers(before), expected)
        ((message, _),) = self.gaps(before)
        self.assertIn("with its package and the commands that run it", message)
        (self.repo / "eslint.config.js").unlink()
        self.assertEqual(self.leftovers(before), [])

    def test_settings_that_something_still_uses_are_no_leftover(self):
        python, script = {"a.py": "x = 1\n", "ruff.toml": ""}, {"a.js": "x\n"}
        lint = {"eslint.config.js": "x\n"}
        for name, files, gone in (
            ("a script", {**python, "cmd/tool": "#!/usr/bin/env python3\n"}, "a.py"),
            ("a check", {**python, "scripts/check": "#!/usr/bin/python3\n"}, "a.py"),
            ("a notebook", {**python, "a.ipynb": "{}\n"}, "a.py"),
            ("settings", {**script, **lint, "eleventy.config.js": "x\n"}, "a.js"),
            ("other files", {**script, "biome.json": "{}\n", "a.css": ""}, "a.js"),
            ("two", {"a.java": "", "b.kt": "", "spotless.gradle": ""}, "b.kt"),
        ):
            with self.subTest(name):
                check = "biome check ." if "biome.json" in files else "eslint ."
                check = "ruff check ." if "ruff.toml" in files else check
                self.start({**files, "Makefile": f"all:\n\t{check}\n"})
                before = project_drift.snapshot(self.repo)
                (self.repo / gone).unlink()
                self.assertEqual(self.leftovers(before), [])

    def test_where_a_leftover_can_stand(self):
        rows = f"{TOOLS}| node | 1 | x |\n| npm | 1 | x |\n"
        once = "Once after cloning: git config core.hooksPath .githooks && npm ci\n"
        self.start(
            {
                "package.json": '{"name": "a"}\n',
                "package-lock.json": "{}\n",
                "a.py": "x = 1\n",
                "Makefile": "all:\n\tnpm test\n",
                "Dockerfile": "FROM x\nRUN npm ci\n",
                "docs/npm.txt": "npm ci\n",
                "ENVIRONMENT.md": f"{once}\n{rows}",
            }
        )
        before = project_drift.snapshot(self.repo)
        (self.repo / "package.json").unlink()
        (self.repo / "package-lock.json").unlink()
        places = {words[0] for words in self.leftovers(before)}
        files = {"Makefile", "Dockerfile", "ENVIRONMENT.md"}
        self.assertEqual(places, files | {"Tools table"})
        # The script of this setup names the package managers of all languages.
        for name in ("Makefile", "Dockerfile"):
            (self.repo / name).unlink()
        self.write({"ENVIRONMENT.md": rows, "scripts/supply_chain.py": "'npm', 'node'"})
        expected = [["Tools table", "node"], ["Tools table", "npm"]]
        self.assertEqual(sorted(self.leftovers(before)), expected)

    def test_another_lock_file(self):
        self.start(
            {
                "package.json": '{"name": "a"}\n',
                "index.js": "x\n",
                "yarn.lock": "",
                ".github/workflows/ci.yml": "a: yarn install\nb: npm test\nc: my-yarn\n",
            }
        )
        before = project_drift.snapshot(self.repo)
        (self.repo / "yarn.lock").unlink()
        # Without another lock file, nobody knows what the project uses now.
        self.assertEqual(self.leftovers(before), [])
        self.write({"package-lock.json": "{}\n"})
        self.assertEqual(self.leftovers(before), [[".github/workflows/ci.yml", "yarn"]])

    def test_a_change_that_removes_nothing(self):
        files = {"a.py": "x = 1\n", "b.py": "", "scripts/check": "ruff check .\n"}
        self.start({**files, "ENVIRONMENT.md": f"{TOOLS}| cargo | 1 | x |\n"})
        before = project_drift.snapshot(self.repo)
        (self.repo / "b.py").unlink()
        self.write({"a.py": "x = 2\n"})
        self.assertEqual(self.leftovers(before), [])


class LimitTests(Base):
    def test_too_much_output_is_no_finding(self):
        self.start({"tools/run.py": "", "README.md": "`tools/run.py`\n" * 99})
        (self.repo / "tools/run.py").unlink()
        self.assertEqual(len(self.gaps()), 1)
        with mock.patch.object(project_drift, "MAX_OUTPUT", 500):
            self.assertEqual(self.gaps(), [])


class MentionTests(Base):
    def test_the_documents_that_name_a_changed_file(self):
        self.start(
            {
                "src/core/engine.py": "",
                "src/core/main.py": "",
                "src/other/main.py": "",
                "README.md": "a\n\nSee `engine.py`.\n\nThe engine.py again.\n",
                "docs/map.md": "- [x](../src/core/engine.py)\n- src/core/main.py\n",
                "docs/words.md": "Your main.py and a search-engine.pyc.\n",
                "CHANGELOG.md": "- New `src/core/engine.py`\n",
            }
        )
        paths = ["src/core/engine.py", "src/core/main.py", "docs/map.md"]
        self.assertEqual(
            project_drift.mentions(self.repo, paths),
            [
                "docs/map.md:1 (src/core/engine.py)",
                "docs/map.md:2 (src/core/main.py)",
                "README.md:3 (src/core/engine.py)",
            ],
        )
        self.assertEqual(project_drift.mentions(self.repo, []), [])
        self.assertEqual(project_drift.mentions(self.repo, ["README.md"]), [])
        self.assertEqual(project_drift.mentions(self.repo, ["no/such.file"]), [])

    def test_a_skill_from_elsewhere_is_not_corrected(self):
        folder = ".prime/agent/skills/forms"
        texts = {
            f"{folder}/SKILL.md": "Start `scripts/fill.py`, then `tools/run.py`.\n",
            f"{folder}/scripts/fill.py": "print(1)\n",
        }
        files = {
            name: {"sha256": hashlib.sha256(text.encode()).hexdigest()}
            for name, text in texts.items()
        }
        record = {".prime/agent/project-sources.json": json.dumps({"files": files})}
        guide = {
            "README.md": "`tools/run.py` uses `fill.py`.\n",
            "tools/run.py": "x = 1\n",
        }
        self.start({**guide, **texts, **record})
        changed = ["tools/run.py", *texts]
        found = project_drift.mentions(self.repo, changed)
        self.assertEqual(found, ["README.md:1 (tools/run.py)"])
        # Changed here, both are the project's own.
        self.write({name: f"{text}# ours\n" for name, text in texts.items()})
        found = project_drift.mentions(self.repo, changed)
        self.assertIn(f"{folder}/SKILL.md:1 (tools/run.py)", found)
        self.assertIn(f"README.md:1 ({folder}/scripts/fill.py)", found)


class OddInputTests(Base):
    def everything(self, before=None) -> None:
        """All functions, which must not raise."""
        before = before or project_drift.snapshot(self.repo)
        json.dumps(before)
        for staged in (False, True):
            for snapshot in (None, before):
                for message, words in self.gaps(snapshot, staged):
                    "".join((message, *words)).encode()
        names = [path.name for path in self.repo.iterdir()]
        self.assertIsInstance(project_drift.mentions(self.repo, names), list)

    def test_no_git(self):
        files = {"app.py": "x = 1\n", "README.md": "`./app.py`\n", "ruff.toml": ""}
        self.start(files)
        shutil.rmtree(self.repo / ".git")
        before = project_drift.snapshot(self.repo)
        self.write({"go.mod": "module a\n", "main.go": "package main\n"})
        self.gaps(before)
        (self.repo / "app.py").unlink()
        self.assertEqual(self.gaps(None), [])
        self.assertEqual(project_drift.mentions(self.repo, ["app.py"]), [])

    def test_a_repository_without_a_commit_or_a_file(self):
        self.everything()
        self.write({"app.py": "x = 1\n", "README.md": "`./app.py`\n"})
        self.everything()
        git(self.repo, "add", "-A")
        self.everything()
        self.assertEqual(self.gaps(None), [])

    def test_a_folder_that_is_not_there(self):
        self.repo = self.repo / "gone"
        self.assertEqual(self.gaps(None), [])
        self.assertEqual(project_drift.mentions(self.repo, ["a.py"]), [])

    def test_unusual_names(self):
        names = (
            "a b/it's.py",
            'say "x".py',
            "tab\there.py",
            "gr\u00fc\u00dfe/\u540d.py",
            "-x.py",
        )
        text = "".join(f"[{n}](<{name}>)\n\n" for n, name in enumerate(names))
        text += "[5](a%20b/it's.py)\n"
        self.start({**dict.fromkeys(names, "x = 1\n"), "docs dir/a b.md": "x\n"})
        self.write({"README.md": text})
        self.commit()
        before = project_drift.snapshot(self.repo)
        for name in names:
            (self.repo / name).unlink()
        found = {name for _, name in self.named()}
        self.assertLessEqual(
            {"a b/it's.py", "gr\u00fc\u00dfe/\u540d.py", "-x.py"}, found
        )
        self.everything(before)

    def test_bytes_that_are_no_text(self):
        self.start({"tools/run.py": "x = 1\n", "a.py": ""})
        path = os.fsencode(self.repo)
        with open(os.path.join(path, b"caf\xe9.py"), "wb") as file:
            file.write(b"\xff\xfe\n")
        with open(os.path.join(path, b"caf\xe9.md"), "wb") as file:
            file.write(b"\xe9t\xe9 `tools/run.py`\r\n`caf\xe9.py`\r\n")
        (self.repo / "zero.md").write_bytes(b"\0\0`tools/run.py`\n")
        self.commit()
        before = project_drift.snapshot(self.repo)
        (self.repo / "tools/run.py").unlink()
        os.unlink(os.path.join(path, b"caf\xe9.py"))
        self.assertIn(("caf?.md", "tools/run.py"), self.named())
        self.everything(before)

    def test_links_and_submodules(self):
        self.start({"a.py": "", "README.md": "`./link.py`, `./dead.md` and `sub/`\n"})
        (self.repo / "link.py").symlink_to("a.py")
        (self.repo / "dead.md").symlink_to("nowhere.md")
        (self.repo / "loop").symlink_to(".")
        git(self.repo, "init", "-q", "sub")
        git(self.repo / "sub", "config", "user.name", "Test User")
        git(self.repo / "sub", "config", "user.email", "test@example.invalid")
        git(self.repo / "sub", "commit", "-q", "--allow-empty", "-m", "Work")
        git(self.repo, "-c", "advice.addEmbeddedRepo=false", "add", "-A")
        self.commit()
        before = project_drift.snapshot(self.repo)
        self.everything(before)
        self.assertEqual(self.named(), [])
        for name in ("link.py", "dead.md", "loop"):
            (self.repo / name).unlink()
        shutil.rmtree(self.repo / "sub")
        self.assert_named(
            ("README.md", "dead.md"), ("README.md", "link.py"), ("README.md", "sub")
        )
        self.everything(before)

    def test_a_merge_is_the_work_of_others(self):
        self.start({"tools/run.py": "", "README.md": "`tools/run.py`\n", "a.py": ""})
        git(self.repo, "switch", "-q", "-c", "side")
        git(self.repo, "rm", "-q", "tools/run.py")
        git(self.repo, "commit", "-q", "-m", "Side")
        git(self.repo, "switch", "-q", "main")
        self.write({"a.py": "x = 1\n"})
        self.commit()
        git(self.repo, "merge", "-q", "--no-commit", "--no-ff", "side")
        self.assert_named()
        self.everything()
        git(self.repo, "commit", "-q", "-m", "Merge")
        self.everything()

    def test_what_others_committed_meanwhile_is_not_this_change(self):
        self.start({"a.py": "x = 1\n", "ruff.toml": ""})
        before = project_drift.snapshot(self.repo)
        self.write({"main.go": "package main\n", "go.mod": "module a\n"})
        self.write(
            {
                "index.html": "<!doctype html>\n<body><p>Hello</p><script></script></body>\n"
            }
        )
        found = [words for _, words in self.gaps(before)]
        for name in ("linter for Go", "vulnerability scan", "browser test"):
            self.assertIn([name], found)
        self.commit()
        self.write({"a.py": "x = 2\n"})
        self.assertEqual(self.gaps(before), [])
        self.write({"b.go": "package main\n"})
        self.assertIn(["linter for Go"], [words for _, words in self.gaps(before)])
        # The same for what others removed.
        files = {"a.py": "x = 1\n", "ruff.toml": "", "b.sh": "ruff check .\n"}
        files |= {"package.json": "{}\n", "scripts/check": "ruff check .\nnpm ci\n"}
        self.start({**files, "ENVIRONMENT.md": f"{TOOLS}| npm | 1 | x |\n"})
        before = project_drift.snapshot(self.repo)
        (self.repo / "a.py").unlink()
        (self.repo / "package.json").unlink()
        self.assertEqual(len(self.gaps(before)), 4)
        self.commit()
        self.write({"b.sh": "echo\n"})
        self.assertEqual(self.gaps(before), [])

    def test_nothing_is_written(self):
        self.start({"tools/run.py": "", "README.md": "`tools/run.py`\n"})
        (self.repo / "tools/run.py").unlink()
        os.utime(self.repo / "README.md", (1, 1))
        index = (self.repo / ".git/index").read_bytes()
        files = sorted(self.repo.rglob("*"))
        self.everything()
        self.assertEqual((self.repo / ".git/index").read_bytes(), index)
        self.assertEqual(sorted(self.repo.rglob("*")), files)


if __name__ == "__main__":
    unittest.main()
