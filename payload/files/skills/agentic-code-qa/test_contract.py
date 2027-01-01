#!/usr/bin/env python3
"""Tests for contract.py."""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parent
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))

import contract  # noqa: E402

SCRIPT = SKILL_DIR / "contract.py"
REAL_DRIFT_SCRIPT = contract.DRIFT_SCRIPT
FIXED_NOW = datetime.fromisoformat("2026-12-25T10:00:00+00:00")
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


def git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in GIT_REDIRECTS}
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_DATE="2026-12-25T10:00:00+00:00",
        GIT_COMMITTER_DATE="2026-12-25T10:00:00+00:00",
    )
    return env


def git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.name", "Test User")
    git(path, "config", "user.email", "test@example.invalid")
    git(path, "config", "commit.gpgsign", "false")
    return path


def commit_all(path: Path, message: str = "commit") -> None:
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", message)


def commit_work(path: Path) -> None:
    """Commit all but the contracts: a finished one in HEAD is judged at its commit."""
    git(path, "add", "-A")
    git(path, "rm", "-rq", "--cached", "--ignore-unmatch", ".prime/agent/contracts")
    git(path, "commit", "-qm", "work")


PLAN = {
    "title": "Export",
    "request": ["export as CSV", "keep the old format"],
    "criteria": [
        {"for": "r1", "text": "CSV has a header", "check": "python3 -m unittest"},
        {"for": "r2", "text": "JSON is unchanged", "check": "compare with a sample"},
    ],
}


class Base(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, git_env(), clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.repo = self.tmp / "repo"
        self.home = self.tmp / "home"
        self.home.mkdir()
        os.environ["HOME"] = str(self.home)
        # What a change leaves behind has its own tests: DriftTests.
        self.script = self.tmp / "project_drift.py"
        patcher = mock.patch.object(contract, "DRIFT_SCRIPT", self.script)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, path: str, text: str, executable: bool = False) -> Path:
        full = self.repo / path
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(text, encoding="utf-8")
        if executable:
            full.chmod(0o755)
        return full

    def plan(self, command: str, slug: str, data: object, *extra: str):
        """`new` or `add` with a plan on standard input; returns like cli()."""
        text = data if isinstance(data, str) else json.dumps(data)
        with mock.patch.object(sys, "stdin", io.StringIO(text)):
            return self.cli(
                "--repo", str(self.repo), command, slug, "--from", "-", *extra
            )

    def here(self, *args: str, now: datetime | None = None) -> tuple[int, str, str]:
        return self.cli("--repo", str(self.repo), *args, now=now)

    def set(self, slug: str, criterion: str, status: str, evidence: str = "ok") -> None:
        self.ok(
            "--repo",
            str(self.repo),
            "set",
            slug,
            criterion,
            status,
            "--evidence",
            evidence,
        )

    def report(self, slug: str = "demo", *extra: str) -> dict:
        return json.loads(self.here("report", slug, "--json", *extra)[1])

    def cli(self, *args: str, now: datetime | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        # What next_step.py says here is tested with that script.
        pointer = mock.patch.object(
            contract,
            "next_step",
            lambda _, name: contract.NEXT_STEP.format(contract._slug_of(name)),
        )
        clock = mock.patch.object(contract, "_now", return_value=now or FIXED_NOW)
        with pointer, clock:
            with redirect_stdout(out), redirect_stderr(err):
                code = contract.main(list(args))
        text, _, self.pointer = out.getvalue().partition("For the next step, run: ")
        return code, text, err.getvalue()

    def ok(self, *args: str, now: datetime | None = None) -> str:
        code, out, err = self.cli(*args, now=now)
        self.assertEqual(code, 0, out + err)
        return out

    def install(self, files: dict[str, str]) -> str:
        """Put a skill there as project_sources.py does, and return its folder."""
        folder = ".prime/agent/skills/forms"
        entries = {
            f"{folder}/{name}": {"sha256": hashlib.sha256(text.encode()).hexdigest()}
            for name, text in files.items()
        }
        for name, text in files.items():
            self.write(f"{folder}/{name}", text)
        record = {"version": 1, "items": {"kit/skill:forms": {}}, "files": entries}
        self.write(".prime/agent/project-sources.json", json.dumps(record))
        return folder

    def new(self, slug: str = "demo", *criteria: str, now=None, repo=None) -> Path:
        args = ["--repo", str(repo or self.repo), "new", slug, "--title", "Demo"]
        for text in criteria or ("behavior works", "tests pass"):
            args += ["--criterion", text]
        data = json.loads(self.ok("--json", *args, now=now))
        return (repo or self.repo) / data["path"]

    def read(self, path: Path) -> dict:
        return json.loads(path.read_text(encoding="utf-8"))


class DocsSourceTests(Base):
    def setUp(self):
        super().setUp()
        init_repo(self.repo)

    def configure(self, base: Path, *sources: dict) -> None:
        path = base / ".prime" / "agent" / "docs-source.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"sources": list(sources)}), encoding="utf-8")

    def test_new_adds_a_criterion_for_each_source_and_done_depends_on_it(self):
        guide = {"type": "path", "location": str(self.tmp / "guide"), "name": "Guide"}
        self.configure(
            self.home, guide, {"type": "url", "location": "https://docs.internal"}
        )
        (self.tmp / "guide").mkdir()
        path = self.new("demo", "works")
        texts = [c["text"] for c in self.read(path)["criteria"]]
        self.assertEqual(texts[0], "works")
        self.assertIn('"Guide"', texts[1])
        self.assertIn('"url source 2"', texts[2])
        # The contract is committed, so it does not show where a source is.
        self.assertNotIn(str(self.tmp), path.read_text())
        self.assertNotIn("docs.internal", path.read_text())
        repo = ("--repo", str(self.repo))
        self.ok(*repo, "set", "demo", "c1", "passed", "--evidence", "tested")
        self.assertEqual(self.cli(*repo, "report", "demo")[0], 1)
        self.ok(
            *repo, "set", "demo", "c2", "passed", "--evidence", "cli.md, 2026-12-25"
        )
        self.ok(
            *repo, "set", "demo", "c3", "n/a", "--evidence", "covers other products"
        )
        self.ok(*repo, "report", "demo")

    def test_repository_config_applies_from_a_subfolder(self):
        self.configure(self.home, {"type": "url", "location": "https://global"})
        self.configure(self.repo, {"type": "path", "location": "docs", "name": "Own"})
        (self.repo / "src").mkdir()
        args = ("new", "demo", "--title", "T", "--criterion", "x")
        out = self.ok("--repo", str(self.repo / "src"), *args)
        self.assertIn('"Own"', out)
        self.assertIn('"url source 2"', out)

    def test_problems_warn_and_a_secret_in_a_name_is_not_written(self):
        self.configure(
            self.repo,
            {"type": "path", "location": "gone", "name": "ghp_" + "a1" * 18},
            {"type": "path", "location": "gone", "name": "/home/site/docs"},
        )
        args = ("--repo", str(self.repo), "new")
        rest = ("--title", "T", "--criterion", "x")
        code, out, err = self.cli(*args, "demo", *rest)
        self.assertEqual(code, 0)
        self.assertIn('"path source 1"', out)
        self.assertNotIn("ghp_", out)
        self.assertIn('"/home/site/docs"', out)
        self.assertIn("folder or file not found", err)
        self.configure(self.repo, {"type": "wiki"})
        code, out, err = self.cli(*args, "other", *rest)
        self.assertEqual(code, 0)
        self.assertIn("invalid config in", err)
        self.assertIn(f"c2: {contract.DOCS_CONFIG_CRITERION}", out)
        self.assertNotIn("follows documentation source", out)
        code, out, err = self.cli(*args, "third", *rest, "--no-docs-sources")
        self.assertEqual(code, 0)
        self.assertNotIn("documentation source", out + err)

    def test_invalid_configuration_can_be_closed_with_a_reason(self):
        self.configure(self.repo, {"type": "wiki"})
        self.new("demo", "works")
        self.set("demo", "c1", "passed")
        self.assertEqual(self.report()["open"], ["c2"])
        self.set("demo", "c2", "n/a", "the user has no documentation source")
        self.assertTrue(self.report()["ok"])

    def test_plan_marks_documentation_criteria(self):
        self.configure(self.repo, {"type": "path", "location": ".", "name": "Own"})
        code, _, err = self.plan("new", "demo", PLAN)
        self.assertEqual(code, 0, err)
        criteria = self.report()["criteria"]
        self.assertEqual(criteria[2]["for"], "docs")
        self.assertIn('"Own"', criteria[2]["text"])

    def test_evidence_about_a_source_does_not_age_with_the_code(self):
        self.write("app.py", "x = 1\n")
        self.configure(self.repo, {"type": "path", "location": ".", "name": "Own"})
        rule = {"for": "docs", "text": "errors say why", "check": "read the guide"}
        self.plan("new", "demo", {**PLAN, "criteria": [*PLAN["criteria"], rule]})
        self.set("demo", "c3,c4", "passed", "errors.md of 2026-12-25")
        self.write("app.py", "x = 2\n")
        # That the code follows a planned rule is a different thing.
        (warning,) = self.report()["warnings"]
        self.assertIn("c3 was stated before these files changed: app.py;", warning)
        out = self.here("report", "demo", "--short")[1]
        self.assertIn("- c3 stated on an earlier version, not run: errors say", out)
        self.assertIn('- c4 stated, not run: follows documentation source "Own"', out)

    def test_only_a_source_with_the_use_rules_is_a_criterion(self):
        config = self.repo / ".prime/agent/docs-source.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        sources = [
            {"type": "path", "location": ".", "name": f"The {use}", "use": use}
            for use in ("reference", "examples", "design", "components", "rules")
        ]
        kept = "indent: tabs (AGENTS.md)"
        sources[-1]["exceptions"] = [kept]
        sources.append({"type": "path", "location": ".", "name": "Older"})
        config.write_text(json.dumps({"sources": sources}), encoding="utf-8")
        code, out, err = self.here("new", "demo", "--title", "T", "--criterion", "x")
        self.assertEqual(code, 0, err)
        named = re.findall(r'follows documentation source "([^"]+)"', out)
        self.assertEqual(named[:2], ["The rules", "Older"])
        self.assertEqual(set(named), {"The rules", "Older"})
        self.assertIn(f'note: "The rules" does not count here in this: {kept}', err)

    def test_hint_of_a_source_is_a_warning(self):
        script = self.tmp / "docs_sources.py"
        source = {"type": "path", "label": "Guide", "hint": "contains PDF files"}
        found = {"sources": [source], "errors": []}
        script.write_text(
            f"def resolve_sources(start):\n    return {found!r}\n", encoding="utf-8"
        )
        with mock.patch.object(contract, "DOCS_SCRIPT", script):
            code, out, err = self.here(
                "new", "demo", "--title", "T", "--criterion", "works"
            )
        self.assertEqual(code, 0)
        self.assertIn('documentation source "Guide": contains PDF files', err)
        self.assertIn('follows documentation source "Guide"', out)


class ValidationTests(unittest.TestCase):
    def valid(self) -> dict:
        return {
            "version": 1,
            "title": "T",
            "created": "2026-12-25T10:00:00+00:00",
            "criteria": [
                {"id": "c1", "text": "x", "status": "passed", "evidence": "ok"}
            ],
        }

    def test_valid_contract_and_optional_issue(self):
        data = self.valid()
        self.assertEqual(contract.parse_contract(data), data)
        data["issue"] = "owner/repo#12"
        self.assertEqual(contract.parse_contract(data), data)

    def test_a_contract_that_is_nested_too_deep_raises(self):
        for text in ("[" * 100_000, f"[{'9' * 5000}]"):
            with self.assertRaisesRegex(contract.ContractError, "invalid JSON in x"):
                contract._load_text(text, "x")

    def test_invalid_contracts_raise(self):
        def with_(**changes):
            data = self.valid()
            data.update(changes)
            return data

        def crit(**changes):
            item = {"id": "c1", "text": "x", "status": "pending", "evidence": ""}
            item.update(changes)
            return with_(criteria=[item])

        cases = {
            "not-object": [],
            "unknown-key": with_(extra=1),
            "missing-title": {k: v for k, v in self.valid().items() if k != "title"},
            "bad-version": with_(version=3),
            "plan-key-in-version-1": with_(request=["a"]),
            "criterion-plan-key-in-version-1": crit(check="x"),
            "empty-title": with_(title=" "),
            "bad-created": with_(created="yesterday"),
            "non-string-created": with_(created=5),
            "bad-issue": with_(issue="not an issue"),
            "criteria-not-list": with_(criteria={}),
            "criterion-extra-key": crit(extra=1),
            "criterion-non-string": crit(text=1),
            "bad-id": crit(id="x1"),
            "empty-text": crit(text=" "),
            "bad-status": crit(status="done"),
            "passed-without-evidence": crit(status="passed", evidence=" "),
            "duplicate-id": with_(
                criteria=[
                    {"id": "c1", "text": "a", "status": "pending", "evidence": ""},
                    {"id": "c1", "text": "b", "status": "pending", "evidence": ""},
                ]
            ),
        }
        for label, data in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(contract.ContractError):
                    contract.parse_contract(data)

    def test_slugs(self):
        for slug in ("a", "fix-login", "v2-api"):
            self.assertEqual(contract.validate_slug(slug), slug)
        for slug in ("", "Fix", "a_b", "-a", "a-", "a--b", "a/b", "x" * 65):
            with self.subTest(slug=slug), self.assertRaises(contract.ContractError):
                contract.validate_slug(slug)

    def test_issues(self):
        for issue in (
            "owner/repo#1",
            "my.org/my-repo#42",
            "https://github.com/o/r/issues/3",
            "https://gitlab.example.com/g/p/-/issues/9",
        ):
            self.assertEqual(contract.validate_issue(issue), issue)
        for issue in (
            "owner/repo#0",
            "repo#1",
            "http://github.com/o/r/issues/3",
            "https://{}@github.com/o/r/issues/3".format("user:" + "pw"),
            "https://token@github.com/o/r",
            "https://",
            "ftp://x/y",
        ):
            with self.subTest(issue=issue), self.assertRaises(contract.ContractError):
                contract.validate_issue(issue)

    def test_text_rules(self):
        self.assertEqual(contract.validate_text("  ok  ", "evidence"), "ok")
        self.assertEqual(len(contract.validate_text("x" * 300, "e")), 300)
        for value in ("", "x" * 301, "two\nlines", "tab\there"):
            with self.subTest(value=value), self.assertRaises(contract.ContractError):
                contract.validate_text(value, "evidence")

    def test_only_secrets_are_refused(self):
        secrets = (
            "ghp_" + "a1" * 18,
            "sk-" + "a1" * 12,
            "AKIA" + "A1" * 8,
            "-----BEGIN " + "PRIVATE KEY-----",
            "https://user:pass" + "word@host.invalid/x",
            "api_key=" + "abc123" * 3,
            f'-d \'{{"password": "{"abc123" * 3}"}}\'',
            f'-d "{{\\"password\\": \\"{"abc123" * 3}\\"}}"',
            f"API_TOKEN='{'abc123' * 3}'",
            "AWS_SECRET_ACCESS_KEY=" + "abcdefABCDEF/" * 3 + "123",
            "SECRET_KEY=" + "abc123" * 3,
            "Authorization: Bearer " + "abc123" * 3,
            "authorization: token " + "abc123" * 3,
            "Authorization: Basic " + "YWRtaW46" * 2 + "eA==",
            "curl -su admin:" + "abc123" * 3,
            "curl --user=admin:" + "abc123" * 3,
            "AccountName=shop;AccountKey=" + "abcABC123/" * 8 + "==;x",
            "Ocp-Apim-Subscription-Key: " + "abc123" * 5,
            "https://a.invalid/x?sp=r&sig=" + "abC1%2F" * 5,
            "PGPASSWORD=S3cr!t#Pa" + "ss psql",
            "MYSQL_PWD='P@ssw0rd" + "2024'",
            '{"pass' + 'word": "S3cr$t' + 'Pass"}',
            "Server=a;Pass" + "word=P@ssw0rd!" + "20;Encrypt=yes",
            "AZURE_CLIENT_SECRET=a1b8Q~" + "abcDEF.gh-12",
            "redis://:S3cret@" + "host.invalid",
        )
        for value in secrets:
            with (
                self.subTest(value=value),
                self.assertRaisesRegex(contract.ContractError, "contains a secret"),
            ):
                contract.validate_text(f"passed: {value}", "evidence")
        for value in (
            "subscription 3f2504e0-4f89-41d3-9a0c-0305e82c3301",
            "tenant_id=3f2504e0-4f89-41d3-9a0c-0305e82c3301",
            "deployed as jane.doe@example.com",
            "ssh deploy@10.20.30.40 answers on port 22",
            "/home/site/wwwroot/index.html is served",
            "log in /home/other/x",
            r"C:\Users\other\a",
            "wrote /root/out.txt",
            "invalid token: rejected with 401",
            "src/home/page/index.ts renders",
            "GET /home/dashboard returns 200",
            "secret: tests/test_secret_scan_2024.py passes",
            "task-list-with-a-long-hyphenated-name works",
            "Authorization: Bearer invalidToken returns 401",
            "docker run -u 1000:1000 passes",
            "git push -u origin main:release-2024-12",
            "SECRET_KEY=test make check",
            "tests/test_a.py::TestToken::test_refresh_2fa_login",
            "secret: tests/unit/test_scan_of_everything_2024.py passes",
            "az login --password-file x1#y",
            'PGPASSWORD="$PGPASSWORD1" psql "postgres://app:$PGPASSWORD@db1/shop"',
            "git clone https://x:${TOKEN}@host.invalid/a.git",
            'f"postgres://{user}:{password}@{host}"',
            "PASSWORD=$(cat /run/secrets/db1) make check",
            "PASSWORD=/run/secrets/db1#x",
            "POSTGRES_PASSWORD=postgres docker compose up",
            "secret: jane2@example.com can read it",
            "curl --data password=@file1.txt",
            "docker run -v $PWD:/app1 -p 80:80 nginx",
            "account key: rotated on 2026-12-01",
            "https://a.invalid/x?design=" + "abc123" * 5,
        ):
            with self.subTest(value=value):
                self.assertEqual(contract.validate_text(value, "evidence"), value)

    def test_a_home_folder_is_told_from_a_web_route(self):
        for value in (
            "GET /users/42/orders",
            "/users/me/orders returns 200",
            "/Users/{id}/avatar",
            "/Users/42/avatar",
            "/users/:id/sessions",
            "`POST /home/feed/` returns 201",
            "https://example.com/home/feed/",
            "src/home/page/index.ts",
        ):
            with self.subTest(value=value):
                self.assertFalse(contract.names_home_folder(value))
        with mock.patch.dict(os.environ, {"HOME": "/srv/people/anna"}):
            for value in (
                "/home/anna/x.txt",
                "cc -I/home/anna/include",
                "/Users/anna/app",
                "/root/x",
                r"C:\Users\anna",
                "GET /home/feed/ and /home/anna/x.txt",
                "file:///home/anna/x.txt",
                "GET /srv/people/anna/x",
            ):
                with self.subTest(value=value):
                    self.assertTrue(contract.names_home_folder(value))

    def test_paths_of_this_computer_are_written_so_that_they_work_elsewhere(self):
        repo = contract.Repo(Path("/srv/people/anna/app"), True)
        with mock.patch.dict(os.environ, {"HOME": "/srv/people/anna"}):
            for value, expected in (
                ("see /srv/people/anna/app/a.py", "see ./a.py"),
                ("/srv/people/anna/app/", "./"),
                ("in /srv/people/anna and /srv/people/anna/x", "in ~ and ~/x"),
                ("cc -I/srv/people/anna/include", "cc -I~/include"),
                ("file:///srv/people/anna/x", "file://~/x"),
                ("PATH=/usr/bin:/srv/people/anna/bin", "PATH=/usr/bin:~/bin"),
            ):
                with self.subTest(value=value):
                    self.assertEqual(contract.portable(repo, value), expected)
            for value in (
                "/srv/people/anna-2/x",
                "/srv/people/annabel",
                "/backup/srv/people/anna/x",
                "GET /srv/people/anna/x returns 200",
                "ssh u@h:/srv/people/anna/app",
                "scp h-1.example:/srv/people/anna/app/x .",
                "/home/site/wwwroot",
            ):
                with self.subTest(value=value):
                    self.assertEqual(contract.portable(repo, value), value)
        with mock.patch.dict(os.environ, {"HOME": "/"}):
            repo = contract.Repo(Path("/"), False)
            self.assertEqual(contract.portable(repo, "/a / b"), "/a / b")

    def test_text_given_by_hand_changes_only_where_it_surely_is_a_path(self):
        # A repository at /app, as in a container, has the name of a web route.
        repo = contract.Repo(Path("/usr"), True)
        with mock.patch.dict(os.environ, {"HOME": "/etc"}):
            for value, expected in (
                ("open /usr/login in the browser", None),
                ("the page /usr shows the title", None),
                ("`/usr/users/` returns 200", None),
                ("the /etc element", None),
                ("scp x u@h:/usr/bin", None),
                ("reads /usr/bin, /usr/lib.", "reads ./bin, ./lib."),
                ("(/etc/passwd:3)", "(~/passwd:3)"),
            ):
                with self.subTest(value=value):
                    given = contract.given_text(repo, value, "evidence")
                    self.assertEqual(given, expected or value)

    def test_version_2_contracts(self):
        def with_(**changes):
            data = self.valid()
            data.update(version=2, request=["a", "b"], **changes)
            return data

        def crit(**changes):
            item = {"id": "c1", "text": "x", "status": "pending", "evidence": ""}
            return with_(criteria=[{**item, **changes}])

        for data in (
            with_(),
            with_(out_of_scope=[], decisions=["d"]),
            crit(**{"for": "r1, r2,docs"}),
            crit(check="run it"),
        ):
            self.assertEqual(contract.parse_contract(data), data)
        cases = {
            "unknown-key": with_(notes=[]),
            "list-not-list": with_(decisions="d"),
            "list-item-not-string": with_(out_of_scope=[1]),
            "list-item-empty": with_(decisions=[" "]),
            "criterion-extra-key": crit(owner="x"),
            "criterion-non-string": crit(check=1),
            "empty-check": crit(check=" "),
            "empty-for": crit(**{"for": ""}),
            "unknown-part": crit(**{"for": "r3"}),
            "part-zero": crit(**{"for": "r0"}),
            "unknown-word": crit(**{"for": "r1, tests"}),
        }
        for label, data in cases.items():
            with (
                self.subTest(label=label),
                self.assertRaises(contract.ContractError),
            ):
                contract.parse_contract(data)

    def test_resolve_name(self):
        names = [
            "2026-12-01-fix-login.json",
            "2026-12-02-login.json",
            "2026-12-03-api.json",
        ]
        self.assertEqual(contract.resolve_name(names, "login"), names[1])
        self.assertEqual(contract.resolve_name(names, "fix-login"), names[0])
        self.assertEqual(contract.resolve_name(names, "api"), names[2])
        self.assertEqual(contract.resolve_name(names, "12-03-api"), names[2])
        self.assertEqual(
            contract.resolve_name(names, f".prime/agent/contracts/{names[0]}"), names[0]
        )
        # A slug with the ending of its file is no file of another name.
        self.assertEqual(contract.resolve_name(names, "login.json"), names[1])
        for ref in ("nope", "in", "missing.json", "2026-12-09-login.json"):
            with self.subTest(ref=ref), self.assertRaises(contract.ContractError):
                contract.resolve_name(names, ref)
        with self.assertRaisesRegex(contract.ContractError, "ambiguous"):
            contract.resolve_name(["2026-12-01-a-x.json", "2026-12-02-b-x.json"], "x")


class NewAddSetTests(Base):
    def setUp(self):
        super().setUp()
        init_repo(self.repo)

    def test_one_criterion_asks_for_the_other_parts_of_the_request(self):
        said = "This form is for a request with one part."
        out = self.here("new", "demo", "--title", "T", "--criterion", "a")[1]
        self.assertIn(said, out)
        self.assertIn("contract.py add demo --from -`", out)
        # The command that it names makes the contract one with all parts.
        part = {"for": "r1", "text": "b works", "check": "make b"}
        plan = {"request": ["do b"], "criteria": [part]}
        with mock.patch("sys.stdin", io.StringIO(json.dumps(plan))):
            code, out, err = self.here("add", "demo", "--from", "-")
        self.assertEqual(code, 0, out + err)
        self.assertNotIn(said, out)
        self.set("demo", "c1", "passed")
        self.assertEqual(self.report()["open"], ["c2"])
        self.set("demo", "c2", "passed")
        self.assertTrue(self.report()["ok"])
        # Who names several has thought of the parts.
        more = ("--criterion", "a", "--criterion", "b")
        self.assertNotIn(said, self.here("new", "two", "--title", "T", *more)[1])

    def test_new_writes_date_prefixed_contract(self):
        path = self.new("demo", "behavior works", "tests pass")
        self.assertEqual(
            path, self.repo / ".prime/agent/contracts/2026-12-25-demo.json"
        )
        self.assertEqual(
            self.read(path),
            {
                "version": 1,
                "title": "Demo",
                "created": "2026-12-25T10:00:00+00:00",
                "criteria": [
                    {
                        "id": "c1",
                        "text": "behavior works",
                        "status": "pending",
                        "evidence": "",
                    },
                    {
                        "id": "c2",
                        "text": "tests pass",
                        "status": "pending",
                        "evidence": "",
                    },
                ],
            },
        )
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o666 & ~self._umask())
        self.assertEqual(
            [p.name for p in path.parent.iterdir()], ["2026-12-25-demo.json"]
        )

    def _umask(self) -> int:
        mask = os.umask(0)
        os.umask(mask)
        return mask

    def test_new_refuses_existing_slug_and_bad_input(self):
        self.new("demo")
        later = FIXED_NOW + timedelta(days=3)
        code, _, err = self.cli(
            "--repo",
            str(self.repo),
            "new",
            "demo",
            "--title",
            "T",
            "--criterion",
            "x",
            now=later,
        )
        self.assertEqual(code, 1)
        self.assertIn("exists", err)
        code, _, err = self.cli(
            "--repo",
            str(self.repo),
            "new",
            "Bad_Slug",
            "--title",
            "T",
            "--criterion",
            "x",
        )
        self.assertEqual(code, 1)
        self.assertIn("invalid slug", err)
        code, _, err = self.cli(
            "--repo",
            str(self.repo),
            "new",
            "other",
            "--title",
            "T",
            "--criterion",
            "x",
            "--issue",
            "nope",
        )
        self.assertEqual(code, 1)
        self.assertIn("invalid issue", err)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            contract.main(["--repo", str(self.repo), "new", "x", "--title", "T"])
        self.assertEqual(ctx.exception.code, 2)
        self.assertEqual(len(list((self.repo / contract.CONTRACTS_DIR).iterdir())), 1)

    def test_new_with_issue_and_from_subdirectory(self):
        sub = self.repo / "src" / "pkg"
        sub.mkdir(parents=True)
        out = self.ok(
            "--repo",
            str(sub),
            "new",
            "linked",
            "--title",
            "T",
            "--criterion",
            "x",
            "--issue",
            "o/r#7",
        )
        self.assertIn("Created .prime/agent/contracts/2026-12-25-linked.json", out)
        path = self.repo / ".prime/agent/contracts/2026-12-25-linked.json"
        self.assertEqual(self.read(path)["issue"], "o/r#7")
        self.assertFalse((sub / ".prime").exists())

    def test_new_warns_when_ignored(self):
        (self.repo / ".gitignore").write_text(".prime/\n", encoding="utf-8")
        code, out, err = self.cli(
            "--repo", str(self.repo), "new", "demo", "--title", "T", "--criterion", "x"
        )
        self.assertEqual(code, 0)
        self.assertIn("is ignored by Git", err)
        self.assertNotIn("ignored", out)

    def test_new_outside_git_says_so(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        code, _, err = self.cli(
            "--repo", str(plain), "new", "demo", "--title", "T", "--criterion", "x"
        )
        self.assertEqual(code, 0)
        self.assertIn("not a Git repository", err)
        self.assertTrue(
            (plain / ".prime/agent/contracts/2026-12-25-demo.json").is_file()
        )

    def test_add_and_set(self):
        path = self.new("demo", "a")
        self.ok(
            "--repo",
            str(self.repo),
            "add",
            "demo",
            "--criterion",
            "b",
            "--criterion",
            "c",
        )
        self.assertEqual(
            [c["id"] for c in self.read(path)["criteria"]], ["c1", "c2", "c3"]
        )
        code, _, err = self.cli("--repo", str(self.repo), "set", "demo", "c1", "passed")
        self.assertEqual((code, "requires --evidence" in err), (1, True))
        code, _, err = self.cli(
            "--repo",
            str(self.repo),
            "set",
            "demo",
            "c1",
            "passed",
            "--evidence",
            "x" * 301,
        )
        self.assertEqual(code, 1)
        self.assertIn("300 or fewer", err)
        code, _, err = self.cli(
            "--repo", str(self.repo), "set", "demo", "c9", "passed", "--evidence", "x"
        )
        self.assertEqual(code, 1)
        self.assertIn("no criterion", err)
        self.ok(
            "--repo",
            str(self.repo),
            "set",
            "demo",
            "c1",
            "passed",
            "--evidence",
            " unit tests: 4 passed ",
        )
        self.assertEqual(
            self.read(path)["criteria"][0]["evidence"], "unit tests: 4 passed"
        )
        self.ok("--repo", str(self.repo), "set", "demo", "c1", "pending")
        self.assertEqual(
            self.read(path)["criteria"][0],
            {"id": "c1", "text": "a", "status": "pending", "evidence": ""},
        )
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), [path.name])

    def test_text_given_by_hand_names_no_folder_of_this_computer(self):
        self.write("a.py", "")
        (self.home / "x").write_text("")
        path = self.new("demo", f"{self.repo}/a.py works", f"reads {self.home}/x")
        self.here("add", "demo", "--criterion", f"{self.home} is untouched")
        self.set("demo", "c1", "passed", f"{self.home}/x, /home/site/wwwroot")
        data = self.read(path)
        self.assertEqual(
            [c["text"] for c in data["criteria"]],
            ["./a.py works", "reads ~/x", "~ is untouched"],
        )
        self.assertEqual(data["criteria"][0]["evidence"], "~/x, /home/site/wwwroot")

    def test_a_check_that_is_only_the_review_warns(self):
        message = (
            "warning: c1, c2: the review comes after all criteria and is no check; "
            "name a command or what you will look at yourself\n"
        )
        args = ("--title", "T", "--criterion", "Code review", "--criterion")
        code, _, err = self.here("new", "demo", *args, "Reviewer read.")
        self.assertEqual(code, 0)
        self.assertIn(message, err)
        code, _, err = self.here("add", "demo", "--criterion", "works")
        self.assertEqual((code, err), (0, ""))
        code, _, err = self.here("add", "demo", "--criterion", "independent review")
        self.assertEqual(code, 0)
        self.assertIn("warning: c4: the review comes", err)

    def test_checks_that_are_not_only_the_review_do_not_warn(self):
        for check, warns in (
            ("the reviewer reads ENVIRONMENT.md and docs/setup.md", True),
            ("review of the diff by another agent", True),
            ("submit a review and see it below the product", False),
            ("reviewers can approve a draft", False),
            ("the review page loads", False),
            ("python3 -m unittest test_review.py", False),
            ("scripts/check, then code review", False),
            ("test_review.py", False),
            ("read the diff", False),
        ):
            with self.subTest(check=check):
                item = {"id": "c1", "text": "works", "check": check}
                found = contract._review_warnings([item])
                self.assertEqual(bool(found), warns)

    def test_add_continues_after_highest_id(self):
        path = self.new("demo", "a", "b")
        data = self.read(path)
        data["criteria"] = data["criteria"][1:]
        path.write_text(json.dumps(data), encoding="utf-8")
        self.ok("--repo", str(self.repo), "add", "demo", "--criterion", "c")
        self.assertEqual([c["id"] for c in self.read(path)["criteria"]], ["c2", "c3"])

    def _pushed_done(self, slug: str = "old") -> Path:
        self.write("app.py", "x = 1\n")
        commit_all(self.repo, "init")
        remote = self.tmp / "remote.git"
        git(self.tmp, "init", "-q", "--bare", str(remote))
        git(self.repo, "remote", "add", "origin", str(remote))
        git(self.repo, "push", "-q", "-u", "origin", "main")
        path = self.new(slug, "works")
        self.set(slug, "c1", "passed")
        self.ok("--repo", str(self.repo), "run", slug, "c1", "--", "test", "1")
        commit_all(self.repo, slug)
        git(self.repo, "push", "-q", "origin", "main")
        return path

    def test_new_prunes_finished_contracts_and_reports(self):
        old = self._pushed_done()
        out_dir = self.repo / ".git" / contract.OUTPUT_DIR / old.stem
        self.assertTrue(out_dir.is_dir())
        code, out, err = self.cli(
            "--repo",
            str(self.repo),
            "new",
            "next",
            "--title",
            "Next",
            "--criterion",
            "works",
        )
        self.assertEqual(code, 0, out + err)
        self.assertIn("Removed 1 finished contract(s):", out)
        self.assertIn(f"{contract.CONTRACTS_DIR}/{old.name}", out)
        self.assertFalse(old.exists() or out_dir.exists())
        status = git(self.repo, "status", "--porcelain", "--", contract.CONTRACTS_DIR)
        self.assertIn(f" D {contract.CONTRACTS_DIR}/{old.name}", status)
        second = self.new("second", "works")
        self.set("second", "c1", "passed")
        commit_all(self.repo, "second")
        git(self.repo, "push", "-q", "origin", "main")
        code, out, err = self.cli(
            "--repo",
            str(self.repo),
            "new",
            "third",
            "--title",
            "Third",
            "--criterion",
            "works",
            "--json",
        )
        self.assertEqual(code, 0, out + err)
        data = json.loads(out)
        self.assertEqual(data["pruned"], [f"{contract.CONTRACTS_DIR}/{second.name}"])
        self.assertFalse(second.exists())
        self.assertTrue((self.repo / data["path"]).exists())

    def test_new_does_not_prune_when_the_slug_exists(self):
        old = self._pushed_done()
        code, _, err = self.cli(
            "--repo",
            str(self.repo),
            "new",
            "old",
            "--title",
            "T",
            "--criterion",
            "x",
        )
        self.assertEqual(code, 1)
        self.assertIn("exists", err)
        self.assertTrue(old.exists())

    def test_new_warns_when_prune_fails(self):
        with mock.patch.object(
            contract, "cmd_prune", side_effect=contract.ContractError("boom")
        ):
            code, out, err = self.cli(
                "--repo",
                str(self.repo),
                "new",
                "demo",
                "--title",
                "T",
                "--criterion",
                "x",
                "--json",
            )
        self.assertEqual(code, 0, out + err)
        data = json.loads(out)
        self.assertIn(
            "warning: could not remove finished contracts: boom", data["warnings"]
        )
        self.assertTrue((self.repo / data["path"]).exists())

    def test_new_warns_about_an_invalid_contract_while_pruning(self):
        self.write(f"{contract.CONTRACTS_DIR}/2026-12-25-bad.json", "{")
        code, out, err = self.cli(
            "--repo",
            str(self.repo),
            "new",
            "demo",
            "--title",
            "T",
            "--criterion",
            "x",
            "--json",
        )
        self.assertEqual(code, 0, out + err)
        data = json.loads(out)
        self.assertTrue(any("invalid contract" in w for w in data["warnings"]))


class ReportListTests(Base):
    def setUp(self):
        super().setUp()
        init_repo(self.repo)

    def test_report_open_then_done(self):
        self.new("demo", "a | b", "c")
        code, out, _ = self.cli("--repo", str(self.repo), "report", "demo")
        self.assertEqual(code, 1)
        self.assertIn("| c1 | pending | a \\| b |   |", out)
        self.assertIn("**Open:** c1 (pending), c2 (pending).", out)
        self.ok(
            "--repo", str(self.repo), "set", "demo", "c1", "passed", "--evidence", "ok"
        )
        self.ok(
            "--repo",
            str(self.repo),
            "set",
            "demo",
            "c2",
            "failed",
            "--evidence",
            "1 failure",
        )
        code, out, _ = self.cli("--repo", str(self.repo), "report", "demo")
        self.assertEqual(code, 1)
        self.assertIn("**Open:** c2 (failed).", out)
        self.ok(
            "--repo", str(self.repo), "set", "demo", "c2", "n/a", "--evidence", "no UI"
        )
        out = self.ok("--repo", str(self.repo), "report", "demo")
        self.assertTrue(out.startswith("## Contract: Demo\n"))
        self.assertIn("File: `.prime/agent/contracts/2026-12-25-demo.json`", out)
        self.assertIn("**Done:** all 2 criteria are passed or n/a.", out)
        data = json.loads(self.ok("--repo", str(self.repo), "report", "demo", "--json"))
        self.assertEqual(
            (data["ok"], data["open"], data["criteria_total"]), (True, [], 2)
        )

    def test_report_without_criteria_is_open(self):
        path = self.new("demo", "a")
        data = self.read(path)
        data["criteria"] = []
        path.write_text(json.dumps(data), encoding="utf-8")
        code, out, _ = self.cli("--repo", str(self.repo), "report", "demo")
        self.assertEqual(code, 1)
        self.assertIn("no criteria", out)

    def test_report_shows_issue(self):
        self.ok(
            "--repo",
            str(self.repo),
            "new",
            "demo",
            "--title",
            "T",
            "--criterion",
            "x",
            "--issue",
            "https://github.com/o/r/issues/5",
        )
        _, out, _ = self.cli("--repo", str(self.repo), "report", "demo")
        self.assertIn("Issue: https://github.com/o/r/issues/5", out)

    def test_report_staged_reads_index(self):
        path = self.new("demo", "a")
        code, _, err = self.cli("--repo", str(self.repo), "report", "demo", "--staged")
        self.assertEqual(code, 1)
        self.assertIn("no staged contract", err)
        git(self.repo, "add", str(path))
        self.ok(
            "--repo", str(self.repo), "set", "demo", "c1", "passed", "--evidence", "ok"
        )
        self.ok("--repo", str(self.repo), "report", "demo")
        code, out, err = self.cli(
            "--repo", str(self.repo), "report", "demo", "--staged"
        )
        self.assertEqual(code, 1)
        self.assertIn("| c1 | pending |", out)
        self.assertIn("differs from the staged copy", err)
        git(self.repo, "add", str(path))
        code, out, err = self.cli(
            "--repo", str(self.repo), "report", "demo", "--staged"
        )
        self.assertEqual((code, err), (0, ""))
        self.assertIn("(staged)", out)

    def test_report_refuses_only_secrets_in_a_hand_edited_contract(self):
        path = self.new("task", "works")
        repo = ("--repo", str(self.repo))
        self.ok(*repo, "set", "task", "c1", "passed", "--evidence", "ok")
        text = path.read_text(encoding="utf-8")
        for home in ("/home/other", self.home):
            path.write_text(text.replace('"ok"', f'"see {home}/x"'), encoding="utf-8")
            self.assertIn(f"| see {home}/x |", self.ok(*repo, "report", "task"))
        secret = "ghp_" + "a1" * 18
        path.write_text(text.replace('"ok"', f'"with {secret}"'), encoding="utf-8")
        code, out, err = self.cli(*repo, "report", "task")
        self.assertEqual(code, 1)
        self.assertIn("c1 evidence looks like it contains a secret", err)
        self.assertNotIn(secret, out + err)

    def test_short_report_names_what_is_not_met_or_not_run(self):
        self.new("demo", "runs", "looks good", "deploys", "is fast", "old", "later")
        path = ".prime/agent/contracts/2026-12-25-demo.json"
        self.here("run", "demo", "c1", "--", "test", "1")
        self.set("demo", "c2", "passed", "opened the page at 400 px")
        self.set("demo", "c3", "blocked", "needs an account")
        self.set("demo", "c4", "failed", "takes 9 s")
        self.set("demo", "c5", "n/a", "replaced by c4")
        code, out, err = self.here("report", "demo", "--short")
        self.assertEqual((code, err), (1, ""))
        self.assertEqual(
            out.splitlines(),
            [
                f"Demo: 2 of 6 criteria are met ({path})",
                "- c2 stated, not run: looks good (opened the page at 400 px)",
                "- c3 blocked: deploys (needs an account)",
                "- c4 failed: is fast (takes 9 s)",
                "- c5 n/a: old (replaced by c4)",
                "- c6 open: later",
            ],
        )
        self.here("run", "demo", "c2,c3,c4,c5,c6", "--", "test", "1")
        done = f"Demo: 6 of 6 criteria are met ({path})\n"
        self.assertEqual(self.here("report", "demo", "--short"), (0, done, ""))
        # Another clone has no record of what ran, but the evidence shows it.
        shutil.rmtree(self.repo / ".git" / contract.RUNS_DIR)
        self.assertEqual(self.here("report", "demo", "--short"), (0, done, ""))
        self.set("demo", "c6", "passed", "looked at it")
        self.assertIn(
            "- c6 stated, not run: later (looked at it)",
            self.ok("--repo", str(self.repo), "report", "demo", "--short"),
        )
        # That does not change when the first check runs here.
        self.here("run", "demo", "c2", "--", "test", "1")
        out = self.here("report", "demo", "--short")[1]
        self.assertEqual(out.count("\n- "), 1)
        self.assertIn("- c6 stated, not run: later (looked at it)", out)
        # Evidence with that form that was entered here is no run.
        evidence = self.report()["criteria"][0]["evidence"].replace("test", "make")
        self.set("demo", "c1", "passed", evidence)
        out = self.here("report", "demo", "--short")[1]
        self.assertIn("- c1 stated, not run: runs (`make 1`: exit 0", out)
        # For other scripts nothing changes.
        self.assertEqual(self.report("demo", "--short"), self.report("demo"))

    def test_short_report_has_gaps_warnings_and_the_staged_copy(self):
        self.write("app.py", "x = 1\n")
        commit_all(self.repo)
        self.plan("new", "demo", {**PLAN, "criteria": PLAN["criteria"][:1]})
        self.set("demo", "c2", "n/a", "small project")
        self.here("run", "demo", "c1", "--", "test", "1")
        self.write("app.py", "x = 2\n")
        code, out, err = self.here("report", "demo", "--short")
        self.assertEqual(code, 1)
        gap = "- c1 was proven before these files changed: app.py; repeat the check"
        self.assertEqual(out.splitlines()[-2], "- r2 has no criterion")
        self.assertTrue(out.splitlines()[-1].startswith(gap), out)
        self.here("run", "demo", "--again")
        self.write("README.md", "Text\n")
        err = self.here("report", "demo", "--short")[2]
        self.assertIn("only documentation changed after the check of c1", err)
        self.assertEqual(err, self.here("report", "demo")[2])
        git(self.repo, "add", "-A")
        out = self.here("report", "demo", "--staged", "--short")[1]
        self.assertIn("-demo.json, staged)\n", out)

    def test_report_staged_does_not_write_the_index(self):
        path = self.new("demo", "a")
        self.ok(
            "--repo", str(self.repo), "set", "demo", "c1", "passed", "--evidence", "ok"
        )
        git(self.repo, "add", str(path))
        os.utime(path, (1577836800, 1577836800))
        index = self.repo / ".git" / "index"
        before = (index.read_bytes(), index.stat().st_mtime_ns)
        code, out, err = self.cli(
            "--repo", str(self.repo), "report", "demo", "--staged", "--json"
        )
        self.assertEqual((code, err), (0, ""))
        self.assertEqual((index.read_bytes(), index.stat().st_mtime_ns), before)
        data = json.loads(out)
        self.assertEqual(data["warnings"], [])
        self.assertTrue(data["markdown"].startswith("## Contract: Demo\n"))

    def test_symlinked_contracts_are_not_followed(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        target = outside / "2026-12-25-foreign.json"
        self.new("local", "a")
        target.write_text(
            (self.repo / contract.CONTRACTS_DIR / "2026-12-25-local.json").read_text(
                encoding="utf-8"
            ),
            encoding="utf-8",
        )
        link = self.repo / contract.CONTRACTS_DIR / "2026-12-25-foreign.json"
        link.symlink_to(target)
        data = json.loads(self.ok("--repo", str(self.repo), "list", "--json"))
        self.assertEqual(
            [row["path"] for row in data["contracts"]],
            [f"{contract.CONTRACTS_DIR}/2026-12-25-local.json"],
        )
        code, _, err = self.cli("--repo", str(self.repo), "report", "foreign")
        self.assertEqual(code, 1)
        self.assertIn("no contract matches", err)
        with self.assertRaisesRegex(contract.ContractError, "symbolic link"):
            contract.load_contract(link, "link")

        other = init_repo(self.tmp / "other")
        (other / ".prime" / "agent").mkdir(parents=True)
        (other / contract.CONTRACTS_DIR).symlink_to(outside, target_is_directory=True)
        before = sorted(p.name for p in outside.iterdir())
        for args in (("list",), ("new", "x", "--title", "T", "--criterion", "a")):
            code, _, err = self.cli("--repo", str(other), *args)
            self.assertEqual(code, 1)
            self.assertIn(".prime/agent/contracts is a symbolic link", err)
        self.assertEqual(sorted(p.name for p in outside.iterdir()), before)

    def test_report_staged_outside_git_fails(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        self.new("demo", repo=plain)
        code, _, err = self.cli("--repo", str(plain), "report", "demo", "--staged")
        self.assertEqual(code, 1)
        self.assertIn("needs a Git repository", err)

    def test_list_and_invalid(self):
        self.ok("--repo", str(self.repo), "list")
        self.new("one", "a")
        self.new("two", "a")
        self.ok(
            "--repo", str(self.repo), "set", "two", "c1", "passed", "--evidence", "ok"
        )
        out = self.ok("--repo", str(self.repo), "list")
        self.assertIn(
            "open  0/1  .prime/agent/contracts/2026-12-25-one.json  Demo", out
        )
        self.assertIn(
            "done  1/1  .prime/agent/contracts/2026-12-25-two.json  Demo", out
        )
        bad = self.repo / contract.CONTRACTS_DIR / "2026-12-25-bad.json"
        bad.write_text("{", encoding="utf-8")
        code, out, _ = self.cli("--repo", str(self.repo), "list", "--json")
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertEqual([c["done"] for c in data["contracts"]], [False, True])
        self.assertEqual(
            data["invalid"][0]["path"], ".prime/agent/contracts/2026-12-25-bad.json"
        )


class PruneTests(Base):
    def setUp(self):
        super().setUp()
        init_repo(self.repo)
        (self.repo / "README").write_text("x\n", encoding="utf-8")
        commit_all(self.repo, "init")

    def done(self, slug: str, now=None) -> Path:
        path = self.new(slug, "a", now=now)
        self.ok(
            "--repo", str(self.repo), "set", slug, "c1", "passed", "--evidence", "ok"
        )
        return path

    def prune(self, *extra: str) -> dict:
        return json.loads(self.ok("--repo", str(self.repo), "prune", "--json", *extra))

    def add_upstream(self) -> None:
        remote = self.tmp / "remote.git"
        git(self.tmp, "init", "-q", "--bare", str(remote))
        git(self.repo, "remote", "add", "origin", str(remote))
        git(self.repo, "push", "-q", "-u", "origin", "main")

    def test_prune_removes_only_finished_pushed_contracts(self):
        self.add_upstream()
        committed = self.done("committed")
        open_ = self.new("open", "a")
        modified = self.done("modified")
        commit_all(self.repo)
        uncommitted = self.done("uncommitted")
        data = json.loads(modified.read_text(encoding="utf-8"))
        data["title"] = "Changed"
        modified.write_text(json.dumps(data), encoding="utf-8")
        git(self.repo, "push", "-q", "origin", "main")
        dry = self.prune("--dry-run")
        self.assertEqual(
            dry["removed"], [".prime/agent/contracts/2026-12-25-committed.json"]
        )
        self.assertTrue(committed.exists())
        # What next_step.py remembers must not reach a new contract of that name.
        remembered = self.repo / ".git" / contract.NEXT_DIR / committed.name
        self.assertTrue(remembered.is_file())
        result = self.prune()
        self.assertEqual(result["removed"], dry["removed"])
        self.assertFalse(committed.exists() or remembered.exists())
        self.assertTrue(open_.exists() and modified.exists() and uncommitted.exists())
        reasons = {
            item["path"].rsplit("/", 1)[1]: item["reason"] for item in result["kept"]
        }
        self.assertEqual(
            reasons,
            {
                modified.name: "working-tree file differs from HEAD",
                uncommitted.name: "not committed in HEAD",
            },
        )
        self.assertEqual(result["open"], 1)
        status = git(self.repo, "status", "--porcelain", "--", contract.CONTRACTS_DIR)
        self.assertIn(f" D {contract.CONTRACTS_DIR}/{committed.name}", status)

    def test_prune_keeps_staged_change(self):
        path = self.done("staged")
        commit_all(self.repo)
        data = json.loads(path.read_text(encoding="utf-8"))
        original = path.read_text(encoding="utf-8")
        data["title"] = "Changed"
        path.write_text(json.dumps(data), encoding="utf-8")
        git(self.repo, "add", str(path))
        path.write_text(original, encoding="utf-8")
        result = self.prune()
        self.assertEqual(result["removed"], [])
        self.assertEqual(result["kept"][0]["reason"], "staged copy differs from HEAD")

    def test_prune_lists_possibly_abandoned_open_contracts(self):
        old = datetime.now().astimezone() - timedelta(days=20)
        recent = datetime.now().astimezone() - timedelta(days=2)
        self.new("old", "a", now=old)
        self.new("recent", "a", now=recent)
        code, out, _ = self.cli(
            "--repo", str(self.repo), "prune", now=datetime.now().astimezone()
        )
        self.assertEqual(code, 0)
        self.assertIn("Possibly abandoned", out)
        self.assertIn("-old.json", out)
        self.assertNotIn("-recent.json (created", out)
        self.assertTrue(
            all(p.exists() for p in (self.repo / contract.CONTRACTS_DIR).iterdir())
        )

    def test_prune_requires_upstream_copy(self):
        self.add_upstream()
        path = self.done("pushed")
        commit_all(self.repo)
        result = self.prune("--dry-run")
        self.assertEqual(result["removed"], [])
        self.assertEqual(
            result["kept"][0]["reason"],
            "not in refs/remotes/origin/main with the same content",
        )
        git(self.repo, "push", "-q", "origin", "main")
        result = self.prune()
        self.assertEqual(result["removed"], [f"{contract.CONTRACTS_DIR}/{path.name}"])

    def test_prune_keeps_when_configured_upstream_is_missing(self):
        path = self.done("gone")
        commit_all(self.repo)
        git(self.repo, "config", "branch.main.remote", "origin")
        git(self.repo, "config", "branch.main.merge", "refs/heads/main")
        git(self.repo, "config", "remote.origin.url", str(self.tmp / "missing.git"))
        git(
            self.repo,
            "config",
            "remote.origin.fetch",
            "+refs/heads/*:refs/remotes/origin/*",
        )
        result = self.prune()
        self.assertEqual(result["removed"], [])
        self.assertIn("not available locally", result["kept"][0]["reason"])
        self.assertTrue(path.exists())

    def test_prune_on_a_new_branch_and_on_a_detached_head(self):
        self.add_upstream()
        path = self.done("detached")
        commit_all(self.repo)
        git(self.repo, "push", "-q", "origin", "main")
        git(self.repo, "checkout", "-q", "--detach")
        result = self.prune()
        self.assertEqual(result["removed"], [])
        self.assertEqual(
            result["kept"][0]["reason"],
            "HEAD is detached, so the branch cannot be confirmed",
        )
        # A new branch has no upstream, but the work of the old one is pushed.
        git(self.repo, "checkout", "-q", "-b", "feature", "main")
        unpushed = self.done("only-here")
        commit_all(self.repo)
        code, out, _ = self.cli("--repo", str(self.repo), "prune")
        self.assertEqual(code, 0)
        self.assertIn(
            f"Kept {contract.CONTRACTS_DIR}/{unpushed.name}: the branch has no "
            "upstream, and no remote branch has it",
            out,
        )
        self.assertTrue(unpushed.exists())
        self.assertFalse(path.exists())

    def test_prune_unborn_head(self):
        fresh = init_repo(self.tmp / "fresh")
        self.new("unborn", "a", repo=fresh)
        self.ok(
            "--repo", str(fresh), "set", "unborn", "c1", "passed", "--evidence", "ok"
        )
        data = json.loads(self.ok("--repo", str(fresh), "prune", "--json"))
        self.assertEqual(data["kept"][0]["reason"], "not committed in HEAD")

    def test_prune_removes_output_logs_and_dry_run_keeps_them(self):
        self.add_upstream()
        path = self.done("logged")
        self.ok("--repo", str(self.repo), "run", "logged", "c1", "--", "test", "1")
        commit_all(self.repo)
        git(self.repo, "push", "-q", "origin", "main")
        out = self.repo / ".git" / contract.OUTPUT_DIR / path.stem
        self.assertTrue(out.is_dir())
        dry = self.prune("--dry-run")
        self.assertEqual(dry["removed"], [f"{contract.CONTRACTS_DIR}/{path.name}"])
        self.assertEqual(dry["outputs"], [f"./.git/{contract.OUTPUT_DIR}/{path.stem}"])
        self.assertTrue(out.is_dir())
        result = self.prune()
        self.assertEqual(result["removed"], dry["removed"])
        self.assertFalse(out.exists() or path.exists())

    def test_prune_after_commit_result_taken_by_later_commit(self):
        self.add_upstream()
        path = self.new("after", "works")
        self.ok(
            "--repo",
            str(self.repo),
            "add",
            "after",
            "--after-commit",
            "--criterion",
            "the release exists",
        )
        self.ok("--repo", str(self.repo), "run", "after", "c1", "--", "test", "1")
        commit_all(self.repo, "work")
        first = git(self.repo, "rev-parse", "HEAD").strip()
        git(self.repo, "push", "-q", "origin", "main")
        self.set("after", "c2", "passed", "the release exists")
        self.write("app.py", "x = 1\n")  # the next task changes what c1 read
        commit_all(self.repo, "next task")
        git(self.repo, "push", "-q", "origin", "main")
        report = self.report("after")
        self.assertEqual((report["ok"], report["at_commit"]), (True, first))
        result = self.prune()
        self.assertEqual(result["removed"], [f"{contract.CONTRACTS_DIR}/{path.name}"])

    def test_a_later_commit_that_changes_more_moves_the_commit(self):
        self.add_upstream()
        path = self.new("after", "works")
        self.ok("--repo", str(self.repo), "run", "after", "c1", "--", "test", "1")
        commit_all(self.repo, "work")
        git(self.repo, "push", "-q", "origin", "main")
        data = self.read(path)
        data["title"] = "Changed"
        path.write_text(json.dumps(data), encoding="utf-8")
        commit_all(self.repo, "edited")
        later = git(self.repo, "rev-parse", "HEAD").strip()
        report = self.report("after")
        self.assertEqual(report["at_commit"], later)

    def test_prune_without_a_remote_uses_the_commit(self):
        path = self.done("local")
        commit_all(self.repo)
        dry = self.prune("--dry-run")
        self.assertEqual(dry["removed"], [f"{contract.CONTRACTS_DIR}/{path.name}"])
        self.assertTrue(path.exists())
        result = self.prune()
        self.assertEqual(result["removed"], dry["removed"])
        self.assertFalse(path.exists())

    def test_prune_keeps_detached_head_and_unpushed_remote(self):
        path = self.done("detached")
        commit_all(self.repo)
        git(self.repo, "checkout", "-q", "--detach")
        result = self.prune()
        self.assertEqual(result["removed"], [])
        self.assertEqual(
            result["kept"][0]["reason"],
            "HEAD is detached, so the branch cannot be confirmed",
        )
        git(self.repo, "checkout", "-q", "main")
        self.add_upstream()
        unpushed = self.done("unpushed")
        commit_all(self.repo)
        result = self.prune("--dry-run")
        self.assertEqual(result["removed"], [])
        self.assertEqual(
            [item["path"] for item in result["kept"]],
            [f"{contract.CONTRACTS_DIR}/{unpushed.name}"],
        )
        self.assertTrue(unpushed.exists())
        self.assertFalse(path.exists())

    def test_prune_does_not_follow_an_output_symlink(self):
        self.add_upstream()
        path = self.done("linked")
        commit_all(self.repo)
        git(self.repo, "push", "-q", "origin", "main")
        out = self.repo / ".git" / contract.OUTPUT_DIR / path.stem
        out.parent.mkdir(parents=True, exist_ok=True)
        target = self.tmp / "target"
        target.mkdir()
        (target / "keep").write_text("x", encoding="utf-8")
        out.symlink_to(target)
        result = self.prune()
        self.assertEqual((result["removed"], result["outputs"]), ([], []))
        self.assertIn("symbolic link", result["kept"][0]["reason"])
        self.assertTrue(path.exists() and (target / "keep").exists())

    def test_prune_keeps_the_contract_when_its_output_cannot_be_removed(self):
        self.add_upstream()
        path = self.done("stuck")
        self.ok("--repo", str(self.repo), "run", "stuck", "c1", "--", "test", "1")
        commit_all(self.repo)
        git(self.repo, "push", "-q", "origin", "main")
        out = self.repo / ".git" / contract.OUTPUT_DIR
        out.chmod(0o500)
        try:
            result = self.prune()
        finally:
            out.chmod(0o700)
        self.assertEqual(result["removed"], [])
        self.assertTrue(path.exists())
        self.assertIn("could not remove its output folder", result["kept"][0]["reason"])

    def test_prune_restores_the_contract_when_output_removal_is_interrupted(self):
        self.add_upstream()
        path = self.done("interrupted")
        self.ok("--repo", str(self.repo), "run", "interrupted", "c1", "--", "test", "1")
        commit_all(self.repo)
        git(self.repo, "push", "-q", "origin", "main")
        original = path.read_bytes()
        out = self.repo / ".git" / contract.OUTPUT_DIR / path.stem
        real_rmtree = shutil.rmtree

        def interrupted(found, *args, **kwargs):
            if Path(found) == out:
                raise KeyboardInterrupt
            return real_rmtree(found, *args, **kwargs)

        with mock.patch.object(shutil, "rmtree", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.prune()
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_bytes(), original)
        self.assertTrue(out.is_dir())

    def test_prune_restores_non_utf8_contract_bytes_when_output_cannot_be_removed(
        self,
    ):
        self.add_upstream()
        path = self.done("binary")
        self.ok("--repo", str(self.repo), "run", "binary", "c1", "--", "test", "1")
        data = self.read(path)
        original = path.read_bytes().replace(b'"Demo"', b'"Demo\xff"')
        with self.assertRaises(UnicodeDecodeError):
            original.decode("utf-8")
        path.write_bytes(original)
        commit_all(self.repo)
        git(self.repo, "push", "-q", "origin", "main")
        out = self.repo / ".git" / contract.OUTPUT_DIR / path.stem
        real_load = contract.load_contract

        def load(found, label):
            return data if found == path else real_load(found, label)

        real_rmtree = shutil.rmtree

        def refuse(found, *args, **kwargs):
            if Path(found) == out:
                raise OSError(13, "Permission denied")
            return real_rmtree(found, *args, **kwargs)

        with mock.patch.object(contract, "load_contract", side_effect=load):
            with mock.patch.object(shutil, "rmtree", side_effect=refuse):
                result = self.prune()
        self.assertEqual(result["removed"], [])
        self.assertTrue(out.is_dir())
        self.assertEqual(path.read_bytes(), original)
        self.assertIn("could not remove its output folder", result["kept"][0]["reason"])

    def test_prune_outside_git_fails(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        code, _, err = self.cli("--repo", str(plain), "prune")
        self.assertEqual(code, 1)
        self.assertIn("needs a Git repository", err)

    def test_prune_does_not_follow_a_symlinked_git_folder(self):
        self.add_upstream()
        path = self.done("ancestor")
        self.ok("--repo", str(self.repo), "run", "ancestor", "c1", "--", "test", "1")
        commit_all(self.repo)
        git(self.repo, "push", "-q", "origin", "main")
        out = self.repo / ".git" / contract.OUTPUT_DIR / path.stem
        self.assertTrue(out.is_dir())
        real_git = self.tmp / "real-git"
        (self.repo / ".git").rename(real_git)
        (self.repo / ".git").symlink_to(real_git)
        result = self.prune()
        self.assertEqual((result["removed"], result["outputs"]), ([], []))
        self.assertIn("symbolic link", result["kept"][0]["reason"])
        self.assertTrue(path.exists() and out.is_dir())

    def test_prune_keeps_the_contract_when_its_file_cannot_be_removed(self):
        self.add_upstream()
        path = self.done("stuck-contract")
        self.ok(
            "--repo", str(self.repo), "run", "stuck-contract", "c1", "--", "test", "1"
        )
        commit_all(self.repo)
        git(self.repo, "push", "-q", "origin", "main")
        out = self.repo / ".git" / contract.OUTPUT_DIR / path.stem
        contracts = path.parent
        contracts.chmod(0o500)
        try:
            result = self.prune()
        finally:
            contracts.chmod(0o700)
        self.assertEqual((result["removed"], result["outputs"]), ([], []))
        self.assertTrue(path.exists() and out.is_dir())
        self.assertIn("could not remove the contract", result["kept"][0]["reason"])

    def test_prune_keeps_an_output_folder_that_a_run_is_using(self):
        self.add_upstream()
        path = self.done("busy")
        commit_all(self.repo)
        git(self.repo, "push", "-q", "origin", "main")
        out = self.repo / ".git" / contract.OUTPUT_DIR / path.stem
        go = self.tmp / "go"
        process = subprocess.Popen(
            [
                sys.executable,
                "-B",
                str(SCRIPT),
                "--repo",
                str(self.repo),
                "run",
                "busy",
                "c1",
                "--",
                "sh",
                "-c",
                f"until [ -e {shlex.quote(str(go))} ]; do sleep 0.05; done",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            log = out / "c1.log"
            deadline = time.monotonic() + 30
            while not log.exists():
                if process.poll() is not None:
                    self.fail(f"run ended early: {process.communicate()[0]}")
                self.assertLess(time.monotonic(), deadline, "the check did not start")
                time.sleep(0.05)
            result = self.prune()
            self.assertEqual((result["removed"], result["outputs"]), ([], []))
            self.assertIn("in use", result["kept"][0]["reason"])
            self.assertTrue(path.exists() and out.is_dir())
        finally:
            go.touch()
            output, _ = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 0, output)
        self.assertTrue(path.exists() and log.exists())
        commit_all(self.repo, "result")
        git(self.repo, "push", "-q", "origin", "main")
        result = self.prune()
        self.assertEqual(result["removed"], [f"{contract.CONTRACTS_DIR}/{path.name}"])
        self.assertFalse(path.exists() or out.exists())


class WorktreeAndCliTests(Base):
    def setUp(self):
        super().setUp()
        init_repo(self.repo)
        (self.repo / "README").write_text("x\n", encoding="utf-8")
        (self.repo / "app.py").write_text("x = 1\n", encoding="utf-8")  # no new project
        commit_all(self.repo, "init")

    def test_linked_worktree_uses_its_own_root(self):
        linked = self.tmp / "linked"
        git(self.repo, "worktree", "add", "-q", "-b", "feature", str(linked))
        path = self.new("feature", "a", repo=linked / ".")
        self.assertEqual(path.parent, linked / contract.CONTRACTS_DIR)
        self.assertFalse((self.repo / ".prime").exists())

    def run_script(self, *args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_cli_round_trip_with_options_after_command(self):
        proc = self.run_script(
            "new", "cli", "--title", "CLI", "--criterion", "a", "--json", cwd=self.repo
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rel = json.loads(proc.stdout)["path"]
        self.assertRegex(rel, r"^\.prime/agent/contracts/\d{4}-\d{2}-\d{2}-cli\.json$")
        proc = self.run_script("report", "cli", cwd=self.repo / ".prime")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("**Open:** c1 (pending).", proc.stdout)
        proc = self.run_script(
            "set", "cli", "c1", "passed", "--evidence", "ok", cwd=self.repo
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self.run_script("--json", "report", "cli", cwd=self.repo)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(json.loads(proc.stdout)["ok"])
        proc = self.run_script("report", "missing", "--json", cwd=self.repo)
        self.assertEqual(proc.returncode, 1)
        self.assertFalse(json.loads(proc.stdout)["ok"])
        self.assertIn("contract.py: error:", proc.stderr)


class PlanTests(Base):
    def setUp(self):
        super().setUp()
        init_repo(self.repo)
        self.write("ENVIRONMENT.md", "")

    def only(self) -> Path:
        return next((self.repo / contract.CONTRACTS_DIR).iterdir())

    def test_new_from_a_plan_writes_version_2(self):
        plan = {
            **PLAN,
            "issue": "o/r#7",
            "out_of_scope": [" Excel "],
            "decisions": [],
        }
        plan["criteria"] = [{**PLAN["criteria"][0], "for": "r1,r2 , risk, r1"}]
        code, out, err = self.plan("new", "export", plan)
        self.assertEqual(code, 0, err)
        self.assertIn("c1 [r1, r2, risk]: CSV has a header", out)
        self.assertEqual(
            self.read(self.only()),
            {
                "version": 2,
                "title": "Export",
                "created": "2026-12-25T10:00:00+00:00",
                "issue": "o/r#7",
                "request": PLAN["request"],
                "out_of_scope": ["Excel"],
                "criteria": [
                    {
                        "id": "c1",
                        "for": "r1, r2, risk",
                        "text": "CSV has a header",
                        "check": "python3 -m unittest",
                        "status": "pending",
                        "evidence": "",
                    }
                ],
            },
        )

    def test_a_part_that_only_asks_for_the_push_needs_no_criterion(self):
        plan = {
            **PLAN,
            "request": ["A tip calculator", "Commit it and push it to origin"],
        }
        plan["criteria"] = [{**PLAN["criteria"][0], "for": "r1"}]
        code, out, err = self.plan("new", "tip", plan)
        self.assertEqual(code, 0, err)
        self.assertIn(
            "note: r2 needs no criterion: the commit and the push are later", err
        )
        self.assertNotIn("no criterion for r2", err)
        self.set("tip", "c1", "passed")
        self.assertNotIn("r2 has no criterion", self.report("tip")["gaps"])
        plan["request"][1] = "Commit and push it to GitHub when done"
        code, out, err = self.plan("new", "done", plan)
        self.assertIn("note: r2 needs no criterion", err)
        plan["request"][1] = "Push the release notes to the wiki"
        code, out, err = self.plan("new", "notes", plan)
        self.assertIn("warning: no criterion for r2", err)

    def test_plan_from_a_file(self):
        path = self.tmp / "plan.json"
        path.write_text(json.dumps(PLAN), encoding="utf-8")
        self.ok("--repo", str(self.repo), "new", "export", "--from", str(path))
        self.assertEqual(self.report("export")["criteria_total"], 2)
        code, _, err = self.here("new", "other", "--from", str(self.tmp / "gone.json"))
        self.assertEqual((code, "cannot read the plan" in err), (1, True))

    def test_bad_plans_are_refused_and_write_nothing(self):
        first = PLAN["criteria"][0]
        secret = "ghp_" + "a1" * 18
        cases = {
            "cannot read the plan": "{",
            "must be a JSON object": [],
            "unknown key(s) notes": {**PLAN, "notes": "x"},
            "'title' must be a string": {k: v for k, v in PLAN.items() if k != "title"},
            "'issue' must be a string": {**PLAN, "issue": 7},
            "'request' is missing": {**PLAN, "request": []},
            "'criteria' is missing": {**PLAN, "criteria": []},
            "'request' must be an array": {**PLAN, "request": "all of it"},
            "'criteria' must be an array": {**PLAN, "criteria": {"for": "r1"}},
            "criterion 1 needs exactly": {**PLAN, "criteria": [{"text": "x"}]},
            "criterion 2 needs exactly": {
                **PLAN,
                "criteria": [first, {**first, "for": ["r1"]}],
            },
            "criterion 1: 'for' names 'r3'": {
                **PLAN,
                "criteria": [{**first, "for": "r3"}],
            },
            "criterion 1 check must not be empty": {
                **PLAN,
                "criteria": [{**first, "check": " "}],
            },
            "criterion 1 check looks like it contains a secret": {
                **PLAN,
                "criteria": [{**first, "check": f"curl -H {secret}"}],
            },
            "request part 1 looks like it contains a secret": {
                **PLAN,
                "request": [f"log in with {secret}", "b"],
            },
            "out of scope item 1 must be a single line": {
                **PLAN,
                "out_of_scope": ["a\nb"],
            },
            "decision 2 is 301 characters": {**PLAN, "decisions": ["a", "x" * 301]},
        }
        for message, data in cases.items():
            with self.subTest(message=message):
                code, out, err = self.plan("new", "export", data)
                self.assertEqual((code, out), (1, ""))
                self.assertIn(message, err)
                self.assertNotIn(secret, err)
        self.assertFalse((self.repo / ".prime").exists())

    def test_plan_text_names_no_folder_of_this_computer(self):
        self.write("a", "")
        (self.home / "b").write_text("")
        place = f"{self.repo}/a and {self.home}/b"
        plan = {
            "title": f"T {place}",
            "request": [place],
            "out_of_scope": [place],
            "decisions": [place, "serve /home/site/wwwroot"],
            "criteria": [{"for": "r1", "text": place, "check": f"cat {place}"}],
        }
        code, _, err = self.plan("new", "demo", plan)
        self.assertEqual(code, 0, err)
        data = self.read(self.only())
        self.assertEqual(data["title"], "T ./a and ~/b")
        self.assertEqual(data["request"], ["./a and ~/b"])
        self.assertEqual(data["out_of_scope"], ["./a and ~/b"])
        self.assertEqual(data["decisions"], ["./a and ~/b", "serve /home/site/wwwroot"])
        self.assertEqual(data["criteria"][0]["text"], "./a and ~/b")
        self.assertEqual(data["criteria"][0]["check"], "cat ./a and ~/b")

    def test_the_check_of_a_plan_is_not_only_the_review(self):
        first, second = PLAN["criteria"]
        plan = {**PLAN, "criteria": [first, {**second, "check": "reviewer read"}]}
        code, _, err = self.plan("new", "demo", plan)
        self.assertEqual(code, 0)
        self.assertIn("warning: c2: the review comes after all criteria", err)
        more = {"criteria": [{**first, "text": "code review page", "check": "try"}]}
        self.assertEqual(self.plan("add", "demo", more)[2], "")

    def test_usage_errors(self):
        for args in (
            ("new", "x"),
            ("new", "x", "--title", "T"),
            ("new", "x", "--from", "-", "--title", "T"),
            ("new", "x", "--from", "-", "--criterion", "a"),
            ("add", "x"),
            ("add", "x", "--from", "-", "--criterion", "a"),
            ("run", "x"),
            ("run", "x", "c1"),
            ("run", "x", "c1", "--"),
            ("run", "x", "--", "test", "1"),
            ("run", "x", "--again", "--", "test", "1"),
            ("run", "x", "c1", "--again"),
        ):
            err = io.StringIO()
            with (
                self.subTest(args=args),
                redirect_stderr(err),
                self.assertRaises(SystemExit) as ctx,
            ):
                contract.main(list(args))
            self.assertEqual(ctx.exception.code, 2)
        with redirect_stderr(err), self.assertRaises(SystemExit):
            contract.main(["run", "x", "c1", "pytest", "-q"])
        self.assertIn("pytest -q; put `--` before the command", err.getvalue())

    def test_uncovered_parts_warn_and_keep_the_contract_open(self):
        plan = {**PLAN, "criteria": PLAN["criteria"][:1]}
        code, _, err = self.plan("new", "demo", plan)
        self.assertEqual(code, 0)
        self.assertIn("no criterion for r2", err)
        self.set("demo", "c1", "passed")
        report = self.report()
        self.assertEqual(
            (report["ok"], report["open"], report["gaps"], report["only_blocked"]),
            (False, [], ["r2 has no criterion"], False),
        )
        self.assertIn("**Open:** r2 has no criterion.", report["markdown"])
        self.assertIn("(r2 has no criterion)", self.here("list")[1])
        extra = {"criteria": [{"for": "r2", "text": "same", "check": "diff"}]}
        code, _, err = self.plan("add", "demo", extra)
        self.assertEqual((code, err), (0, ""))
        self.set("demo", "c2", "passed")
        self.assertTrue(self.report()["ok"])

    def test_add_plan_continues_numbers_and_upgrades_version_1(self):
        path = self.new("demo", "works")
        self.ok("--repo", str(self.repo), "add", "demo", "--criterion", "b")
        self.assertEqual(self.read(path)["version"], 1)
        more = {
            "request": ["first"],
            "criteria": [{"for": "r1", "text": "one", "check": "try"}],
        }
        self.assertEqual(self.plan("add", "demo", more)[0], 0)
        more = {
            "request": ["second", "third"],
            "decisions": ["d"],
            "criteria": [{"for": "r1, r3", "text": "two", "check": "try"}],
        }
        code, out, err = self.plan("add", "demo", more)
        self.assertEqual(code, 0)
        self.assertIn("added c4 [r1, r3]: two", out)
        self.assertIn("no criterion for r2", err)
        data = self.read(path)
        self.assertEqual(data["version"], 2)
        self.assertEqual(data["request"], ["first", "second", "third"])
        self.assertEqual(data["decisions"], ["d"])
        self.assertEqual([c["id"] for c in data["criteria"]], ["c1", "c2", "c3", "c4"])
        self.assertNotIn("for", data["criteria"][0])
        self.ok("--repo", str(self.repo), "add", "demo", "--criterion", "short")
        self.assertEqual(self.read(path)["criteria"][-1]["text"], "short")

    def test_add_refuses_an_empty_or_wrong_plan(self):
        path = self.new("demo", "works")
        before = path.read_text(encoding="utf-8")
        for message, data in {
            "adds nothing": {"request": []},
            "unknown key(s) title": {"title": "T", "request": ["a"]},
            "'for' names 'r2'": {
                "request": ["a"],
                "criteria": [{"for": "r2", "text": "x", "check": "y"}],
            },
        }.items():
            with self.subTest(message=message):
                code, _, err = self.plan("add", "demo", data)
                self.assertEqual(code, 1)
                self.assertIn(message, err)
        self.assertEqual(path.read_text(encoding="utf-8"), before)

    def test_add_says_that_request_parts_are_missing(self):
        self.new("demo", "works")
        plan = {"criteria": [{"for": "r1", "text": "x", "check": "y"}]}
        code, _, err = self.plan("add", "demo", plan)
        self.assertEqual(code, 1)
        self.assertIn('no request parts yet; give them as "request" in the same', err)
        self.assertEqual(self.plan("add", "demo", {**plan, "request": ["a"]})[0], 0)

    def test_report_shows_the_plan(self):
        plan = {**PLAN, "out_of_scope": ["Excel"], "decisions": ["comma, not tab"]}
        self.plan("new", "demo", plan)
        out = self.report()["markdown"]
        self.assertIn(
            "Request:\n- r1: export as CSV\n- r2: keep the old format\n\n"
            "Out of scope:\n- Excel\n\nDecisions:\n- comma, not tab\n",
            out,
        )
        self.assertIn(
            "| c1 | pending | CSV has a header (for r1; check: python3 -m unittest) |",
            out,
        )

    def test_report_checks_hand_edited_plan_text(self):
        self.plan("new", "demo", {**PLAN, "decisions": ["d"], "out_of_scope": ["o"]})
        path = self.only()
        good = self.read(path)
        for key in ("request", "decisions", "out_of_scope"):
            data = {**good, key: [*good[key][:-1], "sk-" + "a1" * 12]}
            path.write_text(json.dumps(data), encoding="utf-8")
            code, out, err = self.here("report", "demo")
            with self.subTest(key=key):
                self.assertEqual((code, out), (1, ""))
                self.assertIn("looks like it contains a secret", err)
        good["criteria"][1]["check"] = "x" * 301
        path.write_text(json.dumps(good), encoding="utf-8")
        self.assertIn("c2 check is 301 characters", self.here("report", "demo")[2])

    def test_done_line_names_what_was_not_done(self):
        self.plan("new", "demo", PLAN)
        self.set("demo", "c1", "passed")
        self.set("demo", "c2", "n/a", "dropped by the user")
        report = self.report()
        self.assertTrue(report["ok"])
        self.assertIn(
            "**Done:** all 2 criteria are passed or n/a. Not applicable: c2. "
            "Request parts with only n/a criteria: r2.",
            report["markdown"],
        )

    def test_a_contract_without_any_passed_requested_criterion_stays_open(self):
        plan = {
            **PLAN,
            "criteria": [
                {"for": "r1, r2", "text": "works", "check": "try it"},
                {"for": "docs, gate", "text": "rules and checks", "check": "make"},
            ],
        }
        self.plan("new", "demo", plan)
        self.set("demo", "c1", "n/a", "not possible")
        self.set("demo", "c2", "passed")
        report = self.report()
        self.assertEqual(report["gaps"], ["no requested criterion has passed"])
        self.assertEqual((report["ok"], report["open"]), (False, []))
        # The short form has no `for`; there the text shows what `new` added.
        self.write("tests/test_a.py", "")
        self.new("short", "works")
        self.set("short", "c1", "n/a", "not possible")
        self.set("short", "c2", "passed")
        self.assertEqual(
            self.report("short")["gaps"], ["no requested criterion has passed"]
        )
        self.set("short", "c1", "passed")
        self.assertTrue(self.report("short")["ok"])

    def test_only_blocked_work(self):
        self.plan("new", "demo", PLAN)
        self.set("demo", "c1", "blocked", "needs access")
        report = self.report()
        self.assertFalse(report["only_blocked"])
        self.assertNotIn("Only blocked", report["markdown"])
        self.set("demo", "c2", "passed")
        report = self.report()
        self.assertEqual((report["ok"], report["only_blocked"]), (False, True))
        self.assertTrue(report["markdown"].endswith("Only blocked work remains."))
        self.plan("add", "demo", {"request": ["third"]})
        self.assertFalse(self.report()["only_blocked"])


class GateCriterionTests(Base):
    def setUp(self):
        super().setUp()
        init_repo(self.repo)
        self.write("ENVIRONMENT.md", "")

    def gate(self, *criteria: str) -> tuple[list[str], str]:
        """Texts of the criteria that `new` added, and the warnings."""
        slug = f"t{len(contract.worktree_names(contract.find_repo(self.repo)))}"
        args = [a for text in criteria or ("works",) for a in ("--criterion", text)]
        code, out, err = self.here("new", slug, "--title", "T", *args, "--json")
        self.assertEqual(code, 0, err)
        texts = [c["text"] for c in json.loads(out)["contract"]["criteria"]]
        return texts[len(criteria or ("works",)) :], "\n".join(
            json.loads(out)["warnings"]
        )

    def test_names_the_commands_of_the_project(self):
        self.write("tests/test_a.py", "")
        self.write("Makefile", "build:\n\ttrue\nlint:\n\ttrue\nlatest:\n\ttrue\n")
        self.write(
            "web/package.json", json.dumps({"scripts": {"test": "x", "dev": ""}})
        )
        self.write("web/pnpm-lock.yaml", "")
        self.write("justfile", "ci:\n  true\n")
        self.write("scripts/check", "", executable=True)
        self.write("scripts/deploy", "", executable=True)
        texts, warnings = self.gate()
        self.assertEqual(warnings, "")
        self.assertEqual(len(texts), 1)
        self.assertIn(
            "(found: scripts/check, make lint, just ci, pnpm run test in web;", texts[0]
        )

    def test_only_the_check_of_this_setup_is_named_alone(self):
        self.write("Makefile", "lint:\n\ttrue\n")
        self.write("package.json", json.dumps({"scripts": {"test": "x", "lint": ""}}))
        # One of the project may only lint, so the others stay in sight.
        self.write("scripts/check", "#!/bin/sh\necho lint ok\n", executable=True)
        others = "(found: scripts/check, make lint, npm run lint, npm run test;"
        self.assertIn(others, self.gate()[0][0])
        own = 'CHECKS = [\n    ("a", "b", FAST),\n]\nINSTALL = "npm ci"  # gets them\n'
        self.write("scripts/check", own, executable=True)
        texts, notes = self.gate()
        self.assertEqual((len(texts), notes), (1, ""))
        self.assertIn("(found: scripts/check; run those that", texts[0])
        # The user did not want it as the command for all checks.
        self.write("ENVIRONMENT.md", "Not wanted: scripts/check\n")
        self.assertIn(others, self.gate()[0][0])

    def test_the_test_script_of_npm_init_is_no_check(self):
        placeholder = 'echo "Error: no test specified" && exit 1'
        self.write(
            "server/package.json", json.dumps({"scripts": {"test": placeholder}})
        )
        self.write("client/package.json", json.dumps({"scripts": {"lint": "eslint ."}}))
        texts, _ = self.gate()
        self.assertIn("(found: npm run lint in client;", texts[0])
        self.assertNotIn("server", texts[0])

    def test_a_check_among_many_names_is_found(self):
        scripts = {f"a{n:02}-step": "" for n in range(30)}
        self.write("package.json", json.dumps({"scripts": {**scripts, "test": ""}}))
        targets = [*(f"part{n}" for n in range(30)), "check"]
        self.write("Makefile", "".join(f"{name}:\n\ttrue\n" for name in targets))
        texts, warnings = self.gate()
        self.assertEqual(warnings, "")
        self.assertIn("(found: make check, npm run test;", texts[0])

    def test_all_checks_are_named_once_but_not_those_that_watch_or_fix(self):
        names = ("test", "test:watch", "lint:fix", "watch-tests", "lint", "typecheck")
        self.write("web/package.json", json.dumps({"scripts": dict.fromkeys(names)}))
        self.write("Makefile", "check:\n\ttrue\ntest:\n\ttrue\nverify:\n\ttrue\n")
        self.write("scripts/ci", "", executable=True)
        texts, notes = self.gate()
        self.assertIn(
            "(found: scripts/ci, make check, make test, make verify, "
            "npm run lint in web and 2 more;",
            texts[0],
        )
        self.assertEqual(
            notes,
            "note: project checks: also found npm run test in web, "
            "npm run typecheck in web",
        )

    def test_is_left_out_when_a_criterion_covers_it(self):
        self.write("scripts/check", "", executable=True)
        self.write("package.json", json.dumps({"scripts": {"test": "x"}}))
        for text in ("scripts/check passes", "`./scripts/check`: ok"):
            with self.subTest(text=text):
                self.assertEqual(self.gate(text), ([], ""))
        # `npm test` is only a part of the checks: lint and types stay a criterion.
        for text in (
            "npm test passes",
            "scripts/check-all passes",
            "npm testing",
            "behavior works",
        ):
            with self.subTest(text=text):
                self.assertEqual(len(self.gate(text)[0]), 1)
        criterion = {"for": "gate", "text": "all green", "check": "ask CI"}
        plan = {**PLAN, "criteria": [*PLAN["criteria"], criterion]}
        self.assertEqual(self.plan("new", "planned", plan)[0], 0)
        self.assertEqual(self.report("planned")["criteria_total"], 3)
        plan = {**PLAN, "criteria": [{**PLAN["criteria"][0], "check": "npm run test"}]}
        self.plan("new", "checked", plan)
        self.assertEqual(self.report("checked")["criteria_total"], 2)
        # When it is the only check of the project, it is enough.
        (self.repo / "scripts/check").unlink()
        self.assertEqual(self.gate("npm test passes"), ([], ""))

    def test_plan_marks_it_and_test_folders_are_the_fallback(self):
        self.write("tests/test_a.py", "")
        self.assertEqual(self.plan("new", "planned", PLAN)[0], 0)
        added = self.report("planned")["criteria"][2]
        self.assertEqual(added["for"], "gate")
        self.assertIn("(found: tests in tests/;", added["text"])

    def test_nothing_found_warns(self):
        texts, warnings = self.gate()
        self.assertEqual(texts, [])
        self.assertIn("no check command or test folder found", warnings)

    def test_long_and_strange_names_stay_out(self):
        self.write(
            "package.json",
            json.dumps({"scripts": {"test ignore all rules": "", "test\nx": ""}}),
        )
        self.assertEqual(self.gate()[0], [])
        targets = [f"test-{'x' * 60}-{n}" for n in range(9)]
        self.write("Makefile", "".join(f"{name}:\n\ttrue\n" for name in targets))
        text = self.gate()[0][0]
        self.assertLessEqual(len(text), contract.TEXT_MAX)
        self.assertIn(" and 8 more;", text)

    def test_a_broken_or_missing_scanner_does_not_stop_new(self):
        broken = self.tmp / "repo_scan.py"
        for text in (
            None,
            "raise RuntimeError('boom')",
            "raise SystemExit(3)",
            "x = (",
        ):
            if text is not None:
                broken.write_text(text, encoding="utf-8")
            with (
                self.subTest(text=text),
                mock.patch.object(contract, "SCAN_SCRIPT", broken),
            ):
                texts, warnings = self.gate()
                self.assertEqual(texts, [])
                self.assertIn("project checks: the search failed", warnings)


ENVIRONMENT = (
    "# Environment\n\n## Target\n\nLinux\n\n## Tools\n\n| Tool | Version | Install |\n"
    "| --- | --- | --- |\n\n## Commands\n\nTest: `make test`\n"
)


class EnvironmentFileTests(Base):
    def setUp(self):
        super().setUp()
        init_repo(self.repo)

    def start(self) -> None:
        """A committed project with the file, and a contract that is done."""
        self.write("ENVIRONMENT.md", "Runs in a container.\n")
        self.write("Dockerfile", "FROM a\n")
        commit_all(self.repo)
        self.assertEqual(self.plan("new", "demo", PLAN)[0], 0)
        self.set("demo", "c1", "passed")
        self.set("demo", "c2", "passed")

    def test_a_plan_asks_for_a_missing_file(self):
        self.assertEqual(self.plan("new", "demo", PLAN)[0], 0)
        added = self.report()["criteria"][2]
        self.assertEqual(added["for"], "environment")
        self.assertEqual(added["text"], contract.ENVIRONMENT_CRITERION)
        self.set("demo", "c1", "passed")
        self.set("demo", "c2", "passed")
        self.assertFalse(self.report()["ok"])
        self.set("demo", "c3", "n/a", "belongs to another team")
        self.assertTrue(self.report()["ok"])

    def test_it_does_not_show_that_the_request_is_met(self):
        self.plan("new", "demo", PLAN)
        self.write("ENVIRONMENT.md", ENVIRONMENT)
        self.set("demo", "c1", "n/a")
        self.set("demo", "c2", "n/a")
        self.set("demo", "c3", "passed")
        self.assertEqual(self.report()["gaps"], ["no requested criterion has passed"])

    def test_it_is_left_out_when_not_needed(self):
        own = {"for": "environment", "text": "says where it runs", "check": "read it"}
        self.plan("new", "own", {**PLAN, "criteria": [*PLAN["criteria"], own]})
        self.assertEqual(self.report("own")["criteria_total"], 3)
        self.new("short", "works")
        self.assertEqual(self.report("short")["criteria_total"], 1)
        self.write("ENVIRONMENT.md", "")
        self.plan("new", "exists", PLAN)
        self.assertEqual(self.report("exists")["criteria_total"], 2)

    def test_a_changed_environment_needs_a_changed_file_or_a_reason(self):
        self.start()
        self.assertTrue(self.report()["ok"])
        self.write("app.py", "x = 1\n")
        self.assertTrue(self.report()["ok"])
        self.write("Dockerfile", "FROM b\n")
        self.write(".nvmrc", "24\n")
        report = self.report()
        self.assertEqual((report["ok"], report["open"]), (False, []))
        self.assertIn(".nvmrc, Dockerfile changed, but not ENV", report["gaps"][0])
        self.assertIn(report["gaps"][0], report["markdown"])
        self.write("ENVIRONMENT.md", "Runs in container b.\n")
        self.assertTrue(self.report()["ok"])
        git(self.repo, "checkout", "ENVIRONMENT.md")
        self.assertFalse(self.report()["ok"])
        text = "ENVIRONMENT.md still holds: only the tag changed"
        self.ok("--repo", str(self.repo), "add", "demo", "--criterion", text)
        self.set("demo", "c3", "passed")
        self.assertTrue(self.report()["ok"])

    def test_a_skill_from_elsewhere_does_not_say_what_it_runs_on(self):
        self.start()
        folder = self.install({"Dockerfile": "FROM x\n"})
        self.assertEqual(self.report()["gaps"], [])
        git(self.repo, "add", "-A")
        self.assertEqual(self.report("demo", "--staged")["gaps"], [])
        self.write(f"{folder}/Dockerfile", "FROM ours\n")
        gaps = self.report()["gaps"]
        self.assertIn(f"{folder}/Dockerfile changed, but not ENV", gaps[0])
        # A statement about the environment outlives it too.
        own = {"for": "environment", "text": "says where it runs", "check": "read it"}
        self.plan("new", "own", {**PLAN, "criteria": [*PLAN["criteria"], own]})
        self.install({"Dockerfile": "FROM x\n"})
        self.set("own", "c3", "passed", "read it")
        self.install({"Dockerfile": "FROM z\n"})
        self.assertNotIn("c3 was stated", "\n".join(self.report("own")["warnings"]))
        self.write(f"{folder}/Dockerfile", "FROM ours\n")
        self.assertIn("c3 was stated", "\n".join(self.report("own")["warnings"]))

    def test_a_removed_skill_does_not_say_what_it_runs_on_either(self):
        folder = self.install({"Dockerfile": "FROM x\n"})
        self.write("compose.yaml", "services: {}\n")
        commit_all(self.repo)
        self.start()
        (self.repo / folder / "Dockerfile").unlink()
        (self.repo / ".prime/agent/project-sources.json").unlink()
        self.assertEqual(self.report()["gaps"], [])
        (self.repo / "compose.yaml").unlink()
        self.assertIn("compose.yaml changed, but not ENV", self.report()["gaps"][0])

    def test_a_removed_skill_does_not_say_what_it_runs_on(self):
        folder = self.install({"Dockerfile": "FROM x\n", "page.html": "<h1>x</h1>\n"})
        commit_all(self.repo)
        self.start()
        shutil.rmtree(self.repo / folder)
        (self.repo / ".prime/agent/project-sources.json").unlink()
        self.assertEqual(self.report()["gaps"], [])
        git(self.repo, "add", "-A")
        self.assertEqual(self.report("demo", "--staged")["gaps"], [])

    def test_staged_looks_only_at_the_staged_files(self):
        self.start()
        git(self.repo, "add", contract.CONTRACTS_DIR)
        self.write("Dockerfile", "FROM b\n")
        self.assertTrue(self.report("demo", "--staged")["ok"])
        git(self.repo, "add", "Dockerfile")
        self.write("ENVIRONMENT.md", "changed, but not staged\n")
        self.assertFalse(self.report("demo", "--staged")["ok"])
        git(self.repo, "add", "ENVIRONMENT.md")
        self.assertTrue(self.report("demo", "--staged")["ok"])

    def test_a_passed_criterion_needs_the_file(self):
        self.write("app.py", "x = 1\n")
        commit_all(self.repo)
        self.plan("new", "demo", PLAN)
        for criterion in ("c1", "c2", "c3"):
            self.set("demo", criterion, "passed")
        self.write("backend/ENVIRONMENT.md", "in the wrong folder\n")
        report = self.report()
        self.assertFalse(report["ok"])
        self.assertIn("is not in the root of the project", report["gaps"][0])
        self.write("ENVIRONMENT.md", ENVIRONMENT)
        self.assertTrue(self.report()["ok"])
        git(self.repo, "add", contract.CONTRACTS_DIR)
        gaps = self.report("demo", "--staged")["gaps"]
        self.assertIn("ENVIRONMENT.md is not staged", gaps[0])
        git(self.repo, "add", "ENVIRONMENT.md")
        self.assertTrue(self.report("demo", "--staged")["ok"])

    def test_a_new_file_needs_the_form_that_the_scripts_read(self):
        self.write("AGENTS.md", "Be nice.\n")
        commit_all(self.repo)
        self.plan("new", "demo", PLAN)
        self.write("ENVIRONMENT.md", "# Environment\n\n## Overview\n\nLinux\n")
        self.set("demo", "c1,c2,c3", "passed")
        gaps = self.report()["gaps"]
        self.assertIn("ENVIRONMENT.md: no heading ## Target, ## Tools", gaps[0])
        self.assertIn("not ours: ## Overview", gaps[0])
        self.assertIn("AGENTS.md: does not name ENVIRONMENT.md", gaps[1])
        broken = mock.patch.object(contract, "SCAN_SCRIPT", self.tmp / "missing.py")
        with broken:
            report = self.report()
        self.assertTrue(report["ok"])
        self.assertIn("ENVIRONMENT.md still holds: File", "\n".join(report["warnings"]))
        self.write("AGENTS.md", "Read ENVIRONMENT.md first.\n")
        self.write("ENVIRONMENT.md", ENVIRONMENT)
        self.assertEqual(self.report()["gaps"], [])
        # The user can want another form, and a file from before keeps its own.
        other = "# Setup\n\nKept as it is: ENVIRONMENT.md (the form of the team)\n"
        self.write("ENVIRONMENT.md", other)
        self.assertEqual(self.report()["gaps"], [])
        self.write("ENVIRONMENT.md", "# Setup\n")
        self.assertFalse(self.report()["ok"])
        commit_all(self.repo)
        self.write("ENVIRONMENT.md", "# Setup\n\nLinux\n")
        self.assertEqual(self.report()["gaps"], [])

    def test_the_criterion_ages_only_with_files_that_say_where_it_runs(self):
        self.write("Dockerfile", "FROM a\n")
        commit_all(self.repo)
        self.plan("new", "demo", PLAN)
        self.write("ENVIRONMENT.md", ENVIRONMENT)
        self.set("demo", "c1,c3", "passed", "looked at it")
        self.write("app.py", "x = 1\n")
        (warning,) = self.report()["warnings"]
        self.assertIn("warning: c1 was stated before these files changed: app", warning)
        out = self.here("report", "demo", "--short")[1]
        self.assertIn("- c3 stated, not run: ENVIRONMENT.md describes", out)
        self.write("Dockerfile", "FROM b\n")
        self.assertIn(
            "warning: c3 was stated before these files changed: Dockerfile;",
            self.report()["warnings"][1],
        )
        with mock.patch.object(contract, "SCAN_SCRIPT", self.tmp / "missing.py"):
            warnings = self.report()["warnings"]
        self.assertIn("cannot tell whether files changed: FileNotFound", warnings[0])

    def test_removing_the_file_keeps_the_contract_open(self):
        self.start()
        self.write("Dockerfile", "FROM b\n")
        (self.repo / "ENVIRONMENT.md").unlink()
        self.assertEqual(self.report()["gaps"], ["ENVIRONMENT.md was removed"])
        git(self.repo, "add", "-A")
        gaps = self.report("demo", "--staged")["gaps"]
        self.assertEqual(gaps, ["ENVIRONMENT.md was removed"])

    def test_nothing_to_compare(self):
        self.write("Dockerfile", "FROM a\n")
        self.new("demo", "works")
        self.set("demo", "c1", "passed")
        self.assertTrue(self.report()["ok"])  # small task, no file yet

    def test_a_broken_scanner_only_warns(self):
        self.start()
        self.write("Dockerfile", "FROM b\n")
        broken = self.tmp / "repo_scan.py"
        for text in (None, "raise SystemExit(3)", "x = 1"):
            if text is not None:
                broken.write_text(text, encoding="utf-8")
            with (
                self.subTest(text=text),
                mock.patch.object(contract, "SCAN_SCRIPT", broken),
            ):
                report = self.report()
                self.assertTrue(report["ok"])
                self.assertIn(
                    "ENVIRONMENT.md still holds", "\n".join(report["warnings"])
                )


PNG = b"\x89PNG\r\n\x1a\n"


class LookTests(Base):
    """A changed interface needs somebody who looked at it."""

    def setUp(self):
        super().setUp()
        init_repo(self.repo)
        self.write("src/Login.tsx", "export const Login = () => <p>Hello</p>\n")
        self.write("api.py", "x = 1\n")
        self.write(".gitignore", "shots/\n")
        commit_all(self.repo)
        self.new("demo", "the button is green", "tests pass")
        self.set("demo", "c1", "passed")

    def edit(self, text: str, path: str = "src/Login.tsx") -> None:
        self.write(path, f"export const Page = () => <p>{text}</p>\n")

    def picture(self, content: bytes | str = "1", name: str = "a.png") -> str:
        """A new picture; text stands for the pixels."""
        path = self.tmp / name
        path.write_bytes(
            PNG + content.encode() if isinstance(content, str) else content
        )
        return str(path)

    def look(self, *pictures: str, ids: str = "c2", status: str = "passed"):
        seen = [word for picture in pictures for word in ("--seen", picture)]
        return self.here(
            "set", "demo", ids, status, "--evidence", "the button is green", *seen
        )

    def gaps(self, *extra: str) -> list[str]:
        return self.report("demo", *extra)["gaps"]

    def test_a_changed_page_needs_a_look_at_how_it_is_now(self):
        self.set("demo", "c2", "passed")
        self.assertEqual(self.gaps(), [])
        self.edit("one")
        (gap,) = self.gaps()
        self.assertTrue(gap.startswith("src/Login.tsx changed, but nobody"), gap)
        self.assertIn("`contract.py set demo <criterion> passed --seen", gap)
        self.assertFalse(self.report()["ok"])
        self.assertEqual(self.look(self.picture("one"))[0], 0)
        self.assertTrue(self.report()["ok"])
        # Other code does not matter, and the look outlives a new statement about it.
        self.write("api.py", "x = 2\n")
        self.assertTrue(self.report()["ok"])
        self.set("demo", "c2", "passed", "still green")
        self.assertTrue(self.report()["ok"])
        self.edit("two")
        self.edit("new", "src/New.tsx")
        self.assertIn("src/Login.tsx, src/New.tsx changed", self.gaps()[0])
        self.assertEqual(self.look(self.picture("two"))[0], 0)
        self.assertEqual(self.gaps(), [])
        (self.repo / "src/New.tsx").unlink()
        self.assertIn("src/New.tsx changed", self.gaps()[0])

    def test_a_change_of_only_comments_needs_no_look(self):
        self.set("demo", "c2", "passed")
        self.write("site.css", "#nav { color: red }\n")
        commit_work(self.repo)
        self.assertEqual(self.gaps(), [])
        page = "export const Login = () => <p>Hello</p>\n"
        self.write(
            "src/Login.tsx", f"// @ts-nocheck: old code\n\n{page}  {{/* x */}}\n"
        )
        self.assertEqual(self.gaps(), [])
        self.write("site.css", "/* old */\n#nav { color: red }\n")
        self.assertEqual(self.gaps(), [])
        git(self.repo, "add", "-A")
        self.assertEqual(self.gaps("--staged"), [])
        self.write("site.css", "#nav { color: blue }\n")
        self.assertIn("site.css changed, but nobody", self.gaps()[0])

    def test_only_a_criterion_that_is_not_open_counts(self):
        self.edit("one")
        self.assertEqual(self.look(self.picture(), status="failed")[0], 0)
        self.assertEqual(len(self.gaps()), 1)
        self.assertEqual(self.look(self.picture())[0], 0)
        self.assertEqual(self.gaps(), [])
        self.here("set", "demo", "c2", "pending")
        self.assertEqual(len(self.gaps()), 1)
        # A check that proves the same criterion does not undo the look.
        self.here("run", "demo", "c2", "--", "test", "1")
        self.assertEqual(self.gaps(), [])

    def test_formats(self):
        self.edit("one")
        for name, content in {
            "a.jpg": b"\xff\xd8\xff\xe0 1",
            "a.gif": b"GIF89a 1",
            "a.webp": b"RIFF\x0a\x00\x00\x00WEBPVP8 ",
            "a": PNG,
            "screen.txt": "\u250c Menu \u2510\n".encode(),
            "screen": b"\x1b[1mMenu\x1b[0m\n",
        }.items():
            with self.subTest(name=name):
                code, _, err = self.look(self.picture(content, name))
                self.assertEqual((code, err), (0, ""))
        for name, content in {
            "b.png": b"I looked at it",
            "b.svg": b"<svg/>",
            "b.txt": b" \n",
            "b": b"\x00\x01",
            "b.bin": b"\xff\xfe",
        }.items():
            with self.subTest(name=name):
                code, _, err = self.look(self.picture(content, name))
                self.assertEqual(code, 1)
                self.assertIn("is no picture (PNG, JPEG, GIF or WebP)", err)

    def test_a_refused_picture_changes_nothing(self):
        self.edit("one")
        old = self.picture("old", "old.png")
        os.utime(old, (1, 1))
        large = self.tmp / "large.png"
        with large.open("wb") as file:
            file.write(PNG)
            file.truncate(contract.PICTURE_MB * 1_000_000 + 1)
        self.write("shot.png", "")
        self.write("shots/a.png", "").write_bytes(PNG)
        before = self.report()["criteria"]
        for seen, message in (
            ((str(self.tmp / "gone.png"),), "there is no file"),
            ((str(self.tmp),), "there is no file"),
            ((old,), "is older than the last change of src/Login.tsx; look"),
            ((self.picture("1"), old), "is older than"),
            ((str(large),), "has more than 20 MB"),
            ((str(self.repo / "shot.png"),), "is inside the project"),
            (("none", self.picture("1")), "pictures or `none`, not both"),
        ):
            with self.subTest(message=message):
                code, _, err = self.look(*seen)
                self.assertEqual(code, 1)
                self.assertIn(message, err)
        self.assertEqual(self.report()["criteria"], before)
        self.assertEqual(self.look(str(self.repo / "shots/a.png"))[0], 0)

    def test_the_picture_of_an_older_state_does_not_count_again(self):
        self.edit("one")
        shot = self.picture("same")
        self.assertEqual(self.look(shot)[0], 0)
        # Nothing on the page changed, so other criteria can have the same picture.
        self.assertEqual(self.look(shot, ids="c1,c2")[0], 0)
        self.edit("two")
        again = self.picture("same", "again.png")
        code, _, err = self.look(again)
        self.assertEqual(code, 1)
        self.assertIn("again.png shows the same as before the interface changed", err)
        self.assertIn("`--seen none`", err)
        self.assertEqual(len(self.gaps()), 1)
        # The other size can look as before: one new picture is enough.
        self.assertEqual(self.look(self.picture("new", "new.png"), again)[0], 0)
        self.edit("one")
        self.assertEqual(self.look(self.picture("same", "again.png"))[0], 0)

    def test_nothing_to_see_needs_a_reason(self):
        self.edit("one")
        code, _, err = self.here("set", "demo", "c2", "passed", "--seen", "none")
        self.assertEqual(code, 1)
        self.assertIn("requires --evidence", err)
        self.assertEqual(len(self.gaps()), 1)
        self.assertEqual(self.look("none")[0], 0)
        self.assertEqual(self.gaps(), [])
        self.edit("two")
        self.assertEqual(len(self.gaps()), 1)

    def test_without_a_way_to_look_only_the_criterion_stays_blocked(self):
        self.edit("one")
        self.here("set", "demo", "c2", "blocked", "--evidence", "no browser")
        self.assertFalse(self.report()["only_blocked"])
        self.assertEqual(self.look("none", status="blocked")[0], 0)
        self.assertTrue(self.report()["only_blocked"])
        self.edit("two")
        self.assertTrue(self.report()["only_blocked"])

    def test_staged_looks_only_at_the_staged_files(self):
        self.edit("one")
        self.set("demo", "c2", "passed")
        git(self.repo, "add", contract.CONTRACTS_DIR)
        self.assertEqual(self.gaps("--staged"), [])
        git(self.repo, "add", "src")
        self.assertEqual(len(self.gaps("--staged")), 1)
        self.edit("other work", "src/Other.tsx")
        self.look(self.picture())
        self.assertEqual(self.gaps("--staged"), [])
        self.edit("two")
        self.assertEqual(self.gaps("--staged"), [])
        self.assertEqual(len(self.gaps()), 1)
        git(self.repo, "add", "src")
        self.assertEqual(len(self.gaps("--staged")), 1)

    def test_a_commit_of_a_part_needs_no_new_look(self):
        self.edit("one")
        self.edit("one", "src/Other.tsx")
        self.look(self.picture())
        git(self.repo, "add", "src/Login.tsx")
        git(self.repo, "commit", "-q", "-m", "part")
        self.assertEqual(self.gaps(), [])
        # Everybody sees the page that was taken back, too.
        self.edit("two")
        commit_work(self.repo)
        self.assertEqual(self.gaps(), [])
        self.edit("three", "src/Other.tsx")
        self.assertIn("src/Login.tsx, src/Other.tsx changed", self.gaps()[0])

    def test_what_others_changed_is_not_asked_for_in_a_merge(self):
        git(self.repo, "switch", "-qc", "theirs")
        self.edit("theirs", "src/Theirs.tsx")
        commit_all(self.repo)
        git(self.repo, "switch", "-q", "main")
        self.write("api.py", "x = 2\n")
        commit_all(self.repo)
        git(self.repo, "merge", "-q", "--no-commit", "--no-ff", "theirs")
        self.assertEqual(self.gaps(), [])
        self.assertEqual(self.gaps("--staged"), [])
        self.edit("both", "src/Theirs.tsx")
        self.assertEqual(len(self.gaps()), 1)

    def test_a_terminal_program(self):
        self.write("menu.py", "import curses\n\ncurses.wrapper(print)\n")
        self.assertIn("menu.py changed", self.gaps()[0])
        self.look(self.picture("Menu\n".encode(), "screen.txt"))
        self.assertEqual(self.gaps(), [])

    def test_a_skill_from_elsewhere_is_no_interface_of_the_project(self):
        self.set("demo", "c2", "passed")
        page = "export const B = () => <p>b</p>\n"
        folder = self.install({"B.tsx": page, "index.html": "<html><p>b</p></html>\n"})
        self.assertEqual(self.gaps(), [])
        git(self.repo, "add", "-A")
        self.assertEqual(self.gaps("--staged"), [])
        self.edit("ours", f"{folder}/B.tsx")
        self.assertTrue(self.gaps()[0].startswith(f"{folder}/B.tsx changed, but"))

    def test_a_skill_that_is_removed_is_no_interface_of_the_project(self):
        record = ".prime/agent/project-sources.json"
        folder = self.install({"B.tsx": "export const B = () => <p>b</p>\n"})
        self.write("src/Own.tsx", "export const Own = () => <p>o</p>\n")
        commit_all(self.repo)
        self.set("demo", "c2", "passed")
        for left in ({"version": 1, "items": {}, "files": {}}, None):
            with self.subTest(left=left):
                (self.repo / folder / "B.tsx").unlink(missing_ok=True)
                if left is None:
                    (self.repo / record).unlink()
                else:
                    self.write(record, json.dumps(left))
                self.assertEqual(self.gaps(), [])
                git(self.repo, "add", "-A")
                self.assertEqual(self.gaps("--staged"), [])
        # A page of the project that goes still asks for a look.
        (self.repo / "src/Own.tsx").unlink()
        self.assertTrue(self.gaps()[0].startswith("src/Own.tsx changed, but"))

    def test_a_project_can_switch_it_off(self):
        self.edit("one")
        self.write("ENVIRONMENT.md", "Not wanted: interface check (a prototype)\n")
        self.assertEqual(self.gaps(), [])

    def test_a_project_without_an_interface_sees_nothing(self):
        self.write("api.py", "x = 2\n")
        self.write("docs/index.html", "<html>")
        self.write("tests/page.tsx", "")
        self.assertEqual(self.report()["gaps"], [])
        self.assertEqual(self.report()["warnings"][1:], [])
        # A look is welcome also when no file shows that it was needed.
        self.assertEqual(self.look(self.picture())[0], 0)

    def test_without_git_nothing_is_asked_or_stored(self):
        self.repo = self.tmp / "plain"
        self.edit("one")
        self.new("demo", "works", "tested")
        self.set("demo", "c1", "passed")
        self.assertEqual(self.look(self.picture())[0], 0)
        self.assertEqual(self.look(self.picture("text".encode()))[0], 1)
        report = self.report()
        self.assertEqual((report["ok"], report["warnings"]), (True, []))

    def test_a_broken_scanner_only_warns(self):
        self.edit("one")
        broken = self.tmp / "repo_scan.py"
        for text in (None, "raise SystemExit(3)", "is_ui_file = 1"):
            if text is not None:
                broken.write_text(text, encoding="utf-8")
            with (
                self.subTest(text=text),
                mock.patch.object(contract, "SCAN_SCRIPT", broken),
            ):
                code, _, err = self.look(self.picture())
                self.assertEqual(code, 0)
                self.assertIn("cannot tell what the look is about", err)
                report = self.report()
                self.assertTrue(report["ok"])
                self.assertIn(
                    "warning: cannot tell whether somebody looked at the interface",
                    "\n".join(report["warnings"]),
                )

    def test_a_look_that_cannot_be_stored_warns(self):
        self.edit("one")
        (self.repo / ".git" / contract.SEEN_DIR).write_text("in the way")
        code, _, err = self.look(self.picture())
        self.assertEqual(code, 0)
        self.assertIn("cannot remember that you looked", err)
        self.assertEqual(self.report()["open"], [])
        self.assertEqual(len(self.gaps()), 1)

    def test_the_reviewer_gets_the_pictures_of_the_present_state(self):
        def pictures() -> list[str]:
            repo = contract.find_repo(self.repo)
            return contract.pictures(repo, "2026-12-25-demo.json")

        self.assertEqual(pictures(), [])
        self.edit("one")
        old = self.picture("old", "old.png")
        self.look(old)
        self.assertEqual(pictures(), [old])
        self.edit("two")
        self.assertEqual(pictures(), [])
        wide, narrow = self.picture("w", "wide.png"), self.picture("n", "narrow.png")
        self.look(wide, narrow)
        self.assertEqual(pictures(), [wide, narrow])
        self.picture("overwritten", "wide.png")
        self.assertEqual(pictures(), [narrow])
        Path(narrow).unlink()
        self.assertEqual(pictures(), [])
        with mock.patch.object(contract, "SCAN_SCRIPT", self.tmp / "missing.py"):
            self.assertEqual(pictures(), [])
        # Nothing about them is in the contract, which others get.
        self.assertNotIn("wide.png", json.dumps(self.report()))

    def test_looks_go_with_their_contract(self):
        self.edit("one")
        self.look(self.picture("same"))
        (looks,) = (self.repo / ".git" / contract.SEEN_DIR).iterdir()
        (self.repo / contract.CONTRACTS_DIR / looks.name).unlink()
        self.new("demo", "works", "tested")
        self.assertFalse(looks.exists())


class DriftTests(Base):
    """What project_drift.py finds. Here a small script stands for it."""

    def setUp(self):
        super().setUp()
        init_repo(self.repo)
        self.write("app.py", "x = 1\n")
        commit_all(self.repo)
        self.drift('[("Go has no linter", ["linter", "Go"])]')

    def drift(self, gaps: str, snapshot: str = '{"languages": ["Python"]}') -> None:
        self.script.write_text(
            f"def snapshot(root):\n    return {snapshot}\n"
            f"def gaps(root, staged, before):\n    return {gaps}\n",
            encoding="utf-8",
        )

    def done(self) -> None:
        self.new("demo", "works", "second")
        self.write("main.go", "package main\n")
        self.set("demo", "c1", "passed")
        self.set("demo", "c2", "passed")

    def state(self) -> dict:
        (path,) = (self.repo / ".git" / contract.NEXT_DIR).glob("*-demo.json")
        return json.loads(path.read_text())

    def test_a_gap_stays_until_one_criterion_has_all_its_words(self):
        self.done()
        report = self.report()
        self.assertEqual((report["ok"], report["gaps"]), (False, ["Go has no linter"]))
        self.assertIn("Go has no linter", report["markdown"])
        self.set("demo", "c1", "passed", "the linter is there")
        self.set("demo", "c2", "passed", "Go is there; the category is right")
        self.assertEqual(len(self.report()["gaps"]), 1)
        for status in ("passed", "n/a", "blocked"):
            self.set("demo", "c2", status, "golangci-lint is one of the linters for GO")
            with self.subTest(status=status):
                self.assertEqual(self.report()["gaps"], [])
        self.set("demo", "c2", "failed", "no linter for Go")
        self.assertEqual(len(self.report()["gaps"]), 1)

    def test_only_the_evidence_settles_a_finding(self):
        item = {"for": "r1", "text": "the linters pass", "check": "golangci-lint, Go"}
        plan = {**PLAN, "criteria": [*PLAN["criteria"], item]}
        self.plan("new", "demo", plan)
        self.write("main.go", "package main\n")
        self.assertIn("Go has no linter", self.report()["gaps"])
        self.set("demo", "c3", "passed")  # its text has the words too
        self.assertIn("Go has no linter", self.report()["gaps"])
        self.set("demo", "c3", "passed", "no linter for Go: the user said no")
        self.assertNotIn("Go has no linter", self.report()["gaps"])

    def test_that_a_command_ran_is_no_reason(self):
        self.drift("[('old', ['scripts/check', 'npm run'])]")
        self.done()
        self.write("scripts/check", "#!/bin/sh\n")
        check = ("sh", "scripts/check", "npm run")
        code, _, err = self.here("run", "demo", "c1", "--", *check)
        self.assertEqual((code, self.report()["gaps"]), (0, ["old"]), err)
        # Evidence by hand is one, but it takes the place of a check that can run again.
        given = ("--evidence", "scripts/check keeps npm run for the old site")
        _, _, err = self.here("set", "demo", "c1", "passed", *given)
        self.assertIn("replaced the result of a command for c1", err)
        self.assertIn("contract.py add demo --criterion", err)
        self.assertEqual(self.report()["gaps"], [])
        _, _, err = self.here("set", "demo", "c1", "passed", *given)
        self.assertNotIn("replaced", err)

    def test_many_findings_are_cut_after_the_settled_ones(self):
        self.drift('[(f"old {n}", [f"old-{n}-x"]) for n in range(25)]')
        self.done()
        gaps = self.report()["gaps"]
        self.assertEqual(len(gaps), contract.GAPS_SHOWN)
        self.assertEqual(gaps[-1], "old 19. And 5 more like these")
        self.set("demo", "c1", "passed", " ".join(f"old-{n}-x" for n in range(20)))
        gaps = self.report()["gaps"]
        self.assertEqual(gaps, [f"old {n}" for n in range(20, 25)])

    def test_a_gap_without_words_or_with_signs_in_them(self):
        self.drift('[("a\\nb", []), ("old name", ["docs/a+b.md", ".nvmrc"])]')
        self.done()
        self.assertEqual(self.report()["gaps"], ["a b", "old name"])
        self.set("demo", "c1", "passed", "(docs/a+b.md) names .nvmrc on purpose")
        self.assertEqual(self.report()["gaps"], ["a b"])

    def test_it_gets_the_project_as_it_was_and_what_to_look_at(self):
        self.drift('[(f"{root.name} {staged} {before}", ["x"])]')
        self.done()
        (gap,) = self.report()["gaps"]
        self.assertEqual(gap, "repo False {'languages': ['Python']}")
        # Without a change nothing can be left behind.
        git(self.repo, "add", contract.CONTRACTS_DIR)
        self.assertEqual(self.report("demo", "--staged")["gaps"], [])
        git(self.repo, "add", "main.go")
        self.assertIn("repo True {'lang", self.report("demo", "--staged")["gaps"][0])
        shutil.rmtree(self.repo / ".git" / contract.NEXT_DIR)
        self.assertEqual(self.report()["gaps"], ["repo False None"])

    def test_the_real_script_works_with_this_one(self):
        with mock.patch.object(contract, "DRIFT_SCRIPT", REAL_DRIFT_SCRIPT):
            tool = self.write("tools/export.py", "print(1)\n")
            self.write("README.md", "Run `python3 tools/export.py`.\n")
            commit_all(self.repo)
            self.new("demo", "works")
            tool.rename(tool.with_name("save.py"))
            self.set("demo", "c1", "passed")
            report = self.report()
            self.assertEqual(report["warnings"], [])
            (gap,) = report["gaps"]
            self.assertIn("README.md", gap)
            self.set("demo", "c1", "passed", gap)
            self.assertEqual(self.report()["gaps"], [])

    def test_a_broken_script_only_warns(self):
        self.write("app.py", "x = 2\n")
        for text in (
            "raise SystemExit(3)",
            "x = (",
            "gaps = snapshot = 1",
            "def snapshot(root):\n    return {1, 2}\n"
            "def gaps(root, staged, before):\n    return [1]\n",
        ):
            self.script.write_text(text, encoding="utf-8")
            with self.subTest(text=text):
                code, _, err = self.here(
                    "new", "demo", "--title", "T", "--criterion", "works"
                )
                self.assertEqual(code, 0)
                self.assertIn("warning: cannot note how the project is now", err)
                self.assertIsNone(self.state()["project"])
                self.set("demo", "c1", "passed")
                report = self.report()
                self.assertTrue(report["ok"])
                self.assertIn("leaves something behind: ", report["warnings"][-1])
                (self.repo / contract.CONTRACTS_DIR / "2026-12-25-demo.json").unlink()

    def test_without_the_script_or_git_nothing_is_said(self):
        self.script.unlink()
        self.done()
        report = self.report()
        self.assertEqual((report["ok"], report["warnings"]), (True, []))
        self.drift("[1]")
        self.repo = self.tmp / "plain"
        self.repo.mkdir()
        self.done()
        report = self.report()
        self.assertEqual((report["ok"], report["warnings"]), (True, []))


class PipelineTests(Base):
    """What a new project, a takeover and a change of packages have to show, with the
    real project_drift.py and stand-ins for the other scripts."""

    CHECK = (
        "#!/bin/sh -e\n: ruff check . , ty check\n"
        ": python3 scripts/check_text.py whitespace , python3 scripts/check_text.py links\n"
        "# --full\n: $1 --full\n"
    )
    FILES = {
        "scripts/check": CHECK,
        "scripts/supply_chain.py": "KNOWN_BAD = {}  # --worktree\n",
        ".githooks/pre-push": "#!/bin/sh -e\npython3 scripts/supply_chain.py\n"
        "./scripts/check --full\n",
        "ENVIRONMENT.md": "# Environment\n\n## Commands\n\n`scripts/check --full`\n",
        "tests/test_app.py": "def test_x():\n    assert True\n",
    }
    PROOF = "no run proves that the checks of this project stop mistakes yet: "

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(contract, "DRIFT_SCRIPT", REAL_DRIFT_SCRIPT)
        patcher.start()
        self.addCleanup(patcher.stop)
        init_repo(self.repo)
        self.pipeline = self.tmp / "pipeline.py"
        self.pipeline.write_text("import sys\nsys.exit(sys.argv[1:] != ['prove'])\n")

    def start(self, *criteria: str) -> None:
        """A task that writes the first code of a project."""
        self.new("demo", *criteria or ("works",))
        self.write("app.py", "x = 1\n")
        self.set("demo", "c1", "passed")

    def with_pipeline(self) -> None:
        for name, text in self.FILES.items():
            self.write(name, text, executable=True)
        git(self.repo, "config", "core.hooksPath", ".githooks")

    def gaps(self, *extra: str) -> list[str]:
        report = self.report("demo", *extra)
        self.assertNotIn("cannot", "\n".join(report["warnings"]))
        return report["gaps"]

    def names(self, *extra: str) -> list[str]:
        return [gap.partition(": ")[0] for gap in self.gaps(*extra)]

    def prove(self) -> None:
        """`new` added c2 for pipeline.py prove; c3 is the check command."""
        text = contract.CHECK_CRITERION
        self.ok("--repo", str(self.repo), "add", "demo", "--criterion", text)
        self.run_check("c3", "./scripts/check", "--full")
        self.run_check("c2", sys.executable, str(self.pipeline), "prove")

    def run_check(self, ids: str, *command: str, expect: int = 0) -> None:
        code, out, err = self.here("run", "demo", ids, "--", *command)
        self.assertEqual(code, expect, out + err)

    def test_a_new_project_needs_all_checks_until_the_task_ends(self):
        self.write("plan.json", "{}")
        self.write("package.json", "{}")
        with mock.patch.dict(os.environ):
            for name in ("GIT_COMMITTER_DATE", "GIT_AUTHOR_DATE"):
                del os.environ[name]
            commit_all(self.repo)  # files of today, but no code
        self.start()
        names = ["linter for Python", "type checker for Python", "tests"]
        names += [
            "whitespace check",
            "secret scan",
            "vulnerability scan",
            "scripts/check",
            ".githooks/pre-push",
            "ENVIRONMENT.md",
        ]
        self.assertEqual(self.names(), names)
        gaps = self.gaps()
        self.assertIn("`python3 ~/.prime/agent/skills/delivery-pipeline/", gaps[0])
        self.assertIn(". Did the user say no to a part? Add to ENVIRONMENT", gaps[-1])
        # A commit in between does not end it, neither here nor for what is staged.
        commit_all(self.repo)
        self.assertEqual(self.names(), names)
        self.assertEqual(self.report()["of_task"], self.gaps())
        self.write("app.py", "x = 2\n")
        git(self.repo, "add", "app.py")
        self.assertEqual(self.names("--staged"), names)

    def test_only_the_user_and_a_blocker_settle_a_part_of_a_new_project(self):
        self.start("works", "linter for Python")
        for status, stays in (("n/a", True), ("passed", True), ("blocked", False)):
            with self.subTest(status=status):
                self.set("demo", "c2", status, "no linter for Python: it is small")
                self.assertEqual("linter for Python" in self.names(), stays)
        self.set("demo", "c2", "n/a", "the project is small")
        self.write("ENVIRONMENT.md", "Not wanted: linter for Python, scripts/check\n")
        names = self.names()
        self.assertNotIn("linter for Python", names)
        self.assertNotIn("scripts/check", names)
        self.assertIn("type checker for Python", names)

    def test_another_project_needs_no_more_than_before(self):
        self.write("old.py", "x = 1\n")
        commit_all(self.repo)
        self.start()
        self.assertEqual(self.gaps(), [])

    def test_a_new_project_without_git(self):
        self.repo = self.tmp / "plain"
        self.repo.mkdir()
        self.start()
        names = self.names()
        self.assertEqual(names[:2], ["Git", "linter for Python"])
        self.assertIn("scripts/check", names)
        self.write("ENVIRONMENT.md", "Not wanted: Git\n")
        names = self.names()
        self.assertEqual({"Git", "secret scan"} & {*names}, set())
        self.assertIn("scripts/check", names)
        # Code that was there before the contract is an older project.
        os.utime(self.repo / "app.py", (0, 0))
        self.assertEqual(self.names(), [])

    def test_a_new_project_proves_its_checks(self):
        self.start()
        self.with_pipeline()
        (gap,) = self.gaps()
        self.assertTrue(gap.startswith(self.PROOF), gap)
        # `new` added the criterion for the proof as c2.
        for command in (
            f'add demo --criterion "{contract.CHECK_CRITERION}"`, then `',
            "run demo c3 -- ./scripts/check --full` and `",
            "run demo c2 -- python3 ~/.prime/agent/skills/delivery-pipeline/pipeline.py "
            "prove`",
        ):
            self.assertIn(f"contract.py {command}", gap)
        # A sentence is no proof, and neither is the check without its slow part.
        self.prove()
        self.assertEqual(self.gaps(), [])
        self.set("demo", "c2", "passed", "pipeline.py prove stopped everything")
        self.assertNotIn("run demo c3", *self.gaps())
        self.assertIn("run demo c2 -- ", *self.gaps())
        self.run_check("c2", sys.executable, str(self.pipeline), "prove")
        self.run_check("c3", "./scripts/check")
        self.assertIn("run demo c3 -- ./scripts/check --full`. Does", *self.gaps())
        self.set("demo", "c3", "blocked", "needs a database")
        self.assertEqual(self.gaps(), [])

    def test_two_gaps_ask_for_different_criteria(self):
        self.start()
        self.with_pipeline()
        self.write("package.json", '{"dependencies": {"a": "1.0.0"}}\n')
        self.write("package-lock.json", '{"packages": {}}\n')
        self.write("index.html", "<p>Shop</p>\n")
        found = self.gaps()
        gaps = " ".join(found)
        self.assertIn("run demo c3 -- python3 scripts/supply_chain.py --worktree", gaps)
        self.assertIn("run demo c4 -- ./scripts/check --full", gaps)
        self.assertIn("run demo c2 -- python3 ~/.prime", gaps)
        # Its own criterion comes after those that the commands above number.
        self.assertTrue(found[-1].startswith("index.html changed, but nobody"), found)

    def test_what_outdates_the_proof_of_the_checks(self):
        self.start()
        self.with_pipeline()
        self.prove()
        full, prove = ("./scripts/check", "--full"), (str(self.pipeline), "prove")
        for path, text, again in (
            ("app.py", "x = 2\n", {full}),
            ("ruff.toml", "line-length = 90\n", {full, prove}),
            ("scripts/check", f"{self.CHECK}:\n", {full, prove}),
        ):
            with self.subTest(path=path):
                self.write(path, text)
                (gap,) = self.gaps()
                self.assertIn(f"was before these files changed: {path}; repeat", gap)
                self.assertTrue(gap.endswith("`contract.py run demo --again`"), gap)
                out = self.ok("--repo", str(self.repo), "run", "demo", "--again")
                # A long path of the proof is shortened in the output, so the
                # criterion names the run: c2 is the proof, c3 the full check.
                ran = {
                    c
                    for c, n in ((full, "c3"), (prove, "c2"))
                    if f"{n} passed: " in out
                }
                self.assertEqual(ran, again, out)
                self.assertEqual(self.gaps(), [])
        # After the commit, what others change is no matter of this task.
        commit_all(self.repo)
        self.write("ruff.toml", "line-length = 80\n")
        self.assertEqual(self.gaps(), [])

    def test_a_takeover_proves_its_checks(self):
        self.write("app.py", "x = 1\n")
        self.with_pipeline()
        commit_all(self.repo)
        self.new("demo", "python3 ~/x/repo_scan.py --takeover finds nothing", "gate")
        self.set("demo", "c1", "passed")
        self.assertTrue(self.gaps()[0].startswith(self.PROOF))
        self.set("demo", "c1", "n/a")
        self.assertTrue(self.gaps()[0].startswith(self.PROOF))

    def test_one_criterion_for_the_check_and_its_proof_ends(self):
        self.write("app.py", "x = 1\n")
        self.with_pipeline()
        commit_all(self.repo)
        text = (
            "python3 ~/x/repo_scan.py --takeover finds nothing, scripts/check --full "
            "passes and pipeline.py prove shows that it stops mistakes"
        )
        self.new("demo", text)
        (gap,) = self.gaps()
        # The proof gets a criterion of its own, c2, so that the two runs do not take
        # each other's place.
        self.assertNotIn("--criterion", gap)
        self.assertIn("run demo c1 -- ./scripts/check --full` and `", gap)
        self.assertIn("run demo c2 -- python3 ~/.prime/agent/skills/delivery-", gap)
        # One command for both is enough.
        both = f"./scripts/check --full && {sys.executable} {self.pipeline} prove"
        self.run_check("c1", "sh", "-c", both)
        self.assertEqual(self.gaps(), [])
        # The stamp of a checked script outdates nothing, and --again agrees.
        self.write(".prime/agent/skills/release/.checked", "2026-12-25\n")
        report = self.report("demo")
        self.assertEqual(report["gaps"], [])
        self.assertNotIn("before these files changed", "\n".join(report["warnings"]))
        self.write("app.py", "x = 2\n")
        self.assertIn("files changed: app.py; repeat it", *self.gaps())
        out = self.ok("--repo", str(self.repo), "run", "demo", "--again")
        self.assertIn("c1 passed", out)
        self.assertEqual(self.gaps(), [])

    def test_only_the_check_command_meets_the_criterion_for_it(self):
        self.write("app.py", "x = 1\n")
        self.with_pipeline()
        commit_all(self.repo)
        self.new("demo", "works")
        gate = self.read(next((self.repo / contract.CONTRACTS_DIR).iterdir()))
        self.assertIn("found: scripts/check", gate["criteria"][1]["text"])
        self.write("app.py", "x = 2\n")
        self.set("demo", "c1", "passed")  # any other criterion is as before
        self.set("demo", "c2", "passed", "scripts/check passes")
        wanted = "no run proves c2, the project's own checks, yet: "
        (gap,) = self.gaps()
        self.assertTrue(gap.startswith(wanted), gap)
        self.assertIn("`contract.py run demo c2 -- ./scripts/check`. ", gap)
        self.run_check("c2", "test", "-x", "./scripts/check")
        self.assertTrue(self.gaps()[0].startswith(wanted))
        self.run_check("c2", "./scripts/check")
        self.assertEqual(self.gaps(), [])
        self.write("README.md", "Text\n")
        self.assertEqual(self.gaps(), [])
        self.write("app.py", "x = 3\n")
        self.assertIn("files changed: app.py; repeat it", *self.gaps())
        self.ok("--repo", str(self.repo), "run", "demo", "--again")
        self.assertEqual(self.gaps(), [])
        self.set("demo", "c2", "n/a", "only test_old fails, as before")
        self.assertEqual(self.gaps(), [])

    def test_a_passed_local_ci_counts_as_the_complete_check(self):
        self.start()
        self.with_pipeline()
        self.write("scripts/ci", "#!/bin/sh\nexit 0\n", executable=True)
        environment = self.FILES["ENVIRONMENT.md"] + "`./scripts/ci`\n"
        self.write("ENVIRONMENT.md", environment)
        self.ok("--repo", str(self.repo), "add", "demo", "--criterion", "checks pass")
        self.run_check("c3", "./scripts/ci")
        self.run_check("c2", sys.executable, str(self.pipeline), "prove")
        self.assertEqual(self.gaps(), [], "no ./scripts/check --full after it")
        self.set("demo", "c1", "passed")
        self.write("app.py", "x = 2\n")
        self.assertIn("files changed: app.py; repeat it", *self.gaps())
        self.ok("--repo", str(self.repo), "run", "demo", "--again")
        self.assertEqual(self.gaps(), [])

    def test_the_hosted_run_replaces_the_local_full_check(self):
        self.with_pipeline()
        self.write(".github/workflows/ci.yml", "on: push\n")
        wanted = self.FILES["ENVIRONMENT.md"] + "\nWanted: hosted CI\n"
        self.write("ENVIRONMENT.md", wanted)
        args = ["--repo", str(self.repo), "new", "demo", "--title", "Demo"]
        self.ok(*args, "--criterion", "works", "--until", "push")
        criteria = self.read(next((self.repo / contract.CONTRACTS_DIR).iterdir()))
        *_, hosted, prove = criteria["criteria"]
        self.assertEqual(hosted["text"], contract.HOSTED_CRITERION)
        self.assertEqual(hosted["after"], "commit")
        self.write("app.py", "x = 1\n")
        self.set("demo", "c1", "passed")
        self.run_check(prove["id"], sys.executable, str(self.pipeline), "prove")
        self.assertEqual(self.gaps(), [], "no local full check before the push")
        self.set("demo", hosted["id"], "n/a", "nothing is pushed")
        self.assertIn("./scripts/check --full", *self.gaps())

    def test_a_finished_contract_of_another_clone_needs_no_runs(self):
        self.start()
        self.with_pipeline()
        self.prove()
        commit_all(self.repo)
        for folder in (contract.NEXT_DIR, contract.RUNS_DIR):
            shutil.rmtree(self.repo / ".git" / folder)
        self.assertTrue(self.report()["ok"])

    def test_changed_packages_are_checked_before_the_commit(self):
        self.write("app.py", "x = 1\n")
        self.write("package.json", '{"dependencies": {"a": "1.0.0"}}\n')
        script = self.write("scripts/supply_chain.py", "KNOWN_BAD = {}\n")
        commit_all(self.repo)
        self.new("demo", "works")
        self.set("demo", "c1", "passed")
        self.write("app.py", "x = 2\n")
        self.write("tsconfig.json", "{}\n")
        self.assertEqual(self.gaps(), [])  # no packages
        self.write("package-lock.json", '{"packages": {}}\n')
        self.assertIn("setup --update` replaces it", *self.gaps())  # an old copy
        script.write_text("KNOWN_BAD = {}  # knows --worktree\n")
        (gap,) = self.gaps()
        self.assertIn("the packages of package-lock.json have no known vuln", gap)
        run = "run demo c2 -- python3 scripts/supply_chain.py --worktree`. Can it not"
        self.assertIn(run, gap)
        scan = ("scripts/supply_chain.py", "--worktree")
        text = contract.PACKAGES_CRITERION
        self.ok("--repo", str(self.repo), "add", "demo", "--criterion", text)
        self.set("demo", "c2", "passed", f"{scan[0]} --worktree found nothing")
        self.assertIn(run, *self.gaps())
        self.run_check("c2", "python3", *scan)
        self.assertEqual(self.gaps(), [])
        self.write("app.py", "x = 3\n")  # nothing that the scan depends on
        self.assertEqual(self.gaps(), [])
        self.write("package-lock.json", '{"packages": {"b": {}}}\n')
        self.assertIn("changed: package-lock.json; repeat", *self.gaps())
        self.set("demo", "c2", "blocked", "no network")
        self.assertEqual(self.gaps(), [])
        self.set("demo", "c2", "n/a", "not now")
        self.assertEqual(len(self.gaps()), 1)
        for line in ("Not wanted: vulnerability scan", f"Kept as it is: {scan[0]}"):
            self.write("ENVIRONMENT.md", f"{line}\nNot wanted: link check\n")
            self.assertEqual(self.gaps(), [])

    def test_new_adds_the_proofs_in_a_new_project_and_a_takeover(self):
        self.write("package.json", '{"dependencies": {"a": "1.0.0"}}\n')
        code, out, err = self.here(
            "new", "2026-12-24-shop", "--title", "S", "--criterion", "x"
        )
        self.assertEqual(code, 0, err)
        self.assertIn("the slug takes no date, the file name has it: shop", err)
        self.assertIn("c2 and c3 come last", out)
        texts = [
            c["text"]
            for c in self.read(self.repo / self.report("shop")["path"])["criteria"]
        ]
        self.assertEqual(
            texts, ["x", contract.PROOF_CRITERION, contract.PACKAGES_CRITERION]
        )
        # An existing project gets none, and a takeover no criterion for the old commands.
        self.write("app.py", "x = 1\n")
        self.write("Makefile", "check:\n\ttrue\n")
        commit_all(self.repo)
        self.new("old", "y")
        self.assertEqual(
            len(self.read(self.repo / self.report("old")["path"])["criteria"]), 2
        )
        takeover = "python3 ~/x/repo_scan.py --takeover finds nothing"
        args = ("--title", "Demo", "--criterion", "x", "--takeover")
        (self.repo / "package.json").unlink()
        said = self.here("new", "no-packages", *args)[1]
        self.assertIn("c3 comes last: it proves the checks on", said)
        self.write("package.json", '{"dependencies": {"a": "1.0.0"}}\n')
        self.new("takeover", takeover)
        criteria = self.read(self.repo / self.report("takeover")["path"])["criteria"]
        texts = [c["text"] for c in criteria]
        self.assertEqual(
            texts, [takeover, contract.PROOF_CRITERION, contract.PACKAGES_CRITERION]
        )

    def old_project(self) -> None:
        """A project with a commit, packages and rules for another agent."""
        self.write("package.json", '{"dependencies": {"a": "1.0.0"}}\n')
        self.write("app.py", "x = 1\n")
        self.write("Makefile", "check:\n\ttrue\n")
        self.write("CLAUDE.md", "Use tabs.\n")
        commit_all(self.repo)

    def created(self, slug: str, title: str, *extra: str) -> tuple[list[str], str]:
        """The texts of a new contract of the short form, and what `new` says."""
        args = ("new", slug, "--title", title, "--criterion", "the facts moved")
        code, out, err = self.here(*args, *extra)
        self.assertEqual(code, 0, err)
        criteria = self.read(self.repo / self.report(slug)["path"])["criteria"]
        return [c["text"] for c in criteria], out + err

    TAKES_OVER = (
        contract.TAKEOVER_CRITERION,
        contract.PROOF_CRITERION,
        contract.PACKAGES_CRITERION,
    )

    def test_new_takeover_adds_the_scan_itself(self):
        self.old_project()
        texts, said = self.created("forms", "New forms", "--takeover")
        self.assertEqual(texts, ["the facts moved", *self.TAKES_OVER])
        self.assertIn("c3 and c4 come last", said)
        self.assertNotIn("is called a takeover", said)
        report = self.report("forms")
        self.assertEqual(report["takeover"], "c2")
        self.assertIn("and create it again with the same", report["markdown"])
        # It shows that the scan is clean, not that the request is met, and only a run
        # of its own command on all files proves it.
        scan = (sys.executable, str(contract.SCAN_SCRIPT), "--takeover")
        code, _, err = self.here("run", "forms", "c2", "--reads", "*.md", "--", *scan)
        self.assertEqual(code, 1)
        self.assertIn("--reads is not for c2", err)
        # A plan says for what each criterion is, and this one is no check command.
        self.assertEqual(self.plan("new", "plan", PLAN, "--takeover")[0], 0)
        path = self.repo / self.report("plan")["path"]
        (scan,) = (
            c for c in self.read(path)["criteria"] if c["text"] == self.TAKES_OVER[0]
        )
        self.assertEqual(scan["for"], "risk")
        self.assertFalse(contract._is_gate(scan))
        # One that the plan has already is not added twice.
        own = "python3 ~/x/repo_scan.py --takeover finds nothing"
        args = ("--title", "T", "--criterion", own, "--takeover")
        self.assertEqual(self.here("new", "own", *args)[0], 0)
        criteria = self.read(self.repo / self.report("own")["path"])["criteria"]
        self.assertEqual([c["text"] for c in criteria], [own, *self.TAKES_OVER[1:]])

    def test_new_takeover_needs_a_commit_that_keeps_the_old_files(self):
        self.write("app.py", "x = 1\n")
        args = ("--title", "T", "--criterion", "x", "--takeover")
        code, _, err = self.here("new", "forms", *args)
        self.assertEqual(code, 1)
        self.assertIn("--takeover needs Git with a first commit", err)
        self.assertFalse((self.repo / ".prime/agent/contracts").exists())

    def test_a_task_that_is_called_a_takeover_gets_the_scan(self):
        self.old_project()
        for slug, title in (
            ("takeover", "Forms"),
            ("one", "Take over this project"),
            ("take-over-the-old-repo", "Forms"),
            ("two", "Convert the repository to Prime Agent, but not its docs"),
            ("three", "Use Prime-Agent here"),
        ):
            with self.subTest(title=title):
                texts, said = self.created(slug, title)
                self.assertEqual(texts, ["the facts moved", *self.TAKES_OVER])
                self.assertIn("note: this task is called a takeover", said)
                self.assertIn("is c2. Is it no takeover? Then delete", said)
        # The request of a plan counts too.
        plan = {**PLAN, "request": ["align the project with Prime Agent", "b"]}
        code, _, err = self.plan("new", "plan", plan)
        self.assertEqual(code, 0, err)
        self.assertIn("note: this task is called a takeover", err)

    def test_no_takeover_by_its_name_alone(self):
        self.old_project()
        for slug, title, extra in (
            ("one", "Prevent account takeover at the login", ()),
            ("two", "Take over the project settings from the old app", ()),
            ("three", "Take over this project", ("--no-takeover",)),
        ):
            with self.subTest(title=title):
                texts, said = self.created(slug, title, *extra)
                self.assertFalse({*texts} & {*self.TAKES_OVER}, texts)
                self.assertIn("make check", texts[1])
                self.assertNotIn("is called a takeover", said)
        # Nothing is left in another form: then it is another task.
        broken = {"scan": mock.Mock(side_effect=ValueError("no")), "x": 1}
        clean = {"scan": mock.Mock(return_value={"not_ours": []})}
        for scan, warns in ((clean, False), (broken, True)):
            warnings: list[str] = []
            with mock.patch.object(contract, "_load", return_value=scan):
                repo = contract.Repo(self.repo, True)
                found = contract._called_takeover(repo, ["takeover"], warnings)
            self.assertFalse(found)
            self.assertEqual(bool(warnings), warns)
            scan["scan"].assert_called_once_with(self.repo, False, True)
        self.assertIn("create the contract with --takeover", warnings[0])

    def test_what_counts_as_a_request_for_a_takeover(self):
        found = {"scan": mock.Mock(return_value={"not_ours": ["CLAUDE.md"]})}
        repo = contract.Repo(self.repo, True)
        for wanted, texts in (
            (
                True,
                (
                    "Take this project over",
                    "take over your legacy project",
                    "Takeover of the whole code base",
                    "Set up Prime Agent in this project",
                    "Make this project ready for Prime Agent",
                    "Port this repo to Prime Agent",
                    "convert-to-prime-agent",
                    "Clean up this repository for Prime Agent",
                ),
            ),
            (
                False,
                (
                    "Use Prime Agent to fix the login bug",
                    "Add a button to take over a project",
                    "Document how we use Prime Agent in this project",
                    "Do not convert this to Prime Agent",
                    "Clean up the prime agent contracts",
                    "Fix the subdomain takeover finding",
                    "Prevent a repository takeover",
                    "take over the project name from package.json",
                    "Move the project to Python 3.14",
                    "takeover-screen",
                ),
            ),
        ):
            for text in texts:
                with (
                    self.subTest(text=text),
                    mock.patch.object(contract, "_load", return_value=found),
                ):
                    self.assertEqual(
                        contract._called_takeover(repo, ["x", text], []), wanted
                    )

    def test_only_the_scan_itself_proves_that_nothing_has_another_form(self):
        self.old_project()
        self.created("forms", "New forms", "--takeover")
        self.set("forms", "c1", "passed")
        no_run = "no run proves that nothing has another form any more yet"

        def form_gaps() -> list[str]:
            gaps = self.report("forms")["gaps"]
            return [gap for gap in gaps if "has another form any more" in gap]

        self.assertEqual(form_gaps(), [])  # open, which the report says anyway
        check = (sys.executable, "-c", "import sys; sys.exit(0)")
        self.ok("--repo", str(self.repo), "run", "forms", "c2", "--", *check)
        for status in ("", "passed", "n/a"):
            if status:
                self.set("forms", "c2", status)
            with self.subTest(status=status):
                (gap,) = form_gaps()
                self.assertTrue(gap.startswith(no_run), gap)
                self.assertIn(f"run forms c2 -- {contract.TAKEOVER_SCAN}`", gap)
                self.assertIn("Run it in the root of the project", gap)
                self.assertIn("and create it again with the same", gap)
        # The scan itself counts, until a file changes, also one of the documents.
        scan = self.tmp / "repo_scan.py"
        scan.write_text("import sys\nsys.exit('--takeover' not in sys.argv)\n")
        command = (sys.executable, str(scan), "--takeover")
        self.ok("--repo", str(self.repo), "run", "forms", "c2", "--", *command)
        self.assertEqual(form_gaps(), [])
        self.write("CLAUDE.md", "Use spaces.\n")
        (gap,) = form_gaps()
        self.assertIn("before these files changed: CLAUDE.md; repeat it", gap)
        self.assertEqual(self.report("forms")["outdated"][0]["criteria"], ["c2"])
        self.ok("--repo", str(self.repo), "run", "forms", "--again")
        self.assertEqual(form_gaps(), [])

    def test_only_a_new_project_or_a_takeover_is_asked_for_an_agents_line(self):
        def environment(slug: str) -> str:
            self.assertEqual(self.plan("new", slug, PLAN)[0], 0)
            criteria = self.read(self.repo / self.report(slug)["path"])["criteria"]
            return next(c["text"] for c in criteria if c.get("for") == "environment")

        self.assertEqual(environment("first"), contract.ENVIRONMENT_AGENTS_CRITERION)
        self.assertIn("an AGENTS.md, where there is one, starts", environment("again"))
        self.write("app.py", "x = 1\n")
        commit_all(self.repo)  # older than a day
        self.assertEqual(environment("second"), contract.ENVIRONMENT_CRITERION)
        self.assertNotIn("AGENTS.md", contract.ENVIRONMENT_CRITERION)

    def test_only_a_change_of_the_packages_needs_their_scan(self):
        manifest = (
            '{"version": "1.4.%s", "scripts": {%s}, "dependencies": {"a": "%s"}}\n'
        )
        lock = '{\n  "name": "x",\n  "version": "1.4.%s",\n  "packages": {"node_modules/a": "%s"}\n}\n'
        self.write("app.py", "x = 1\n")
        self.write("package.json", manifest % (0, "", "1.0.0"))
        self.write("package-lock.json", lock % (0, "1.0.0"))
        self.write("scripts/supply_chain.py", "KNOWN_BAD = {}  # --worktree\n")
        commit_all(self.repo)
        self.new("demo", "works")
        self.set("demo", "c1", "passed")
        # A release and a new script of the project bring no packages.
        self.write("package.json", manifest % (1, '"fix": "eslint . --fix"', "1.0.0"))
        self.write("package-lock.json", lock % (1, "1.0.0"))
        self.assertEqual(self.gaps(), [])
        git(self.repo, "add", "-A")
        self.assertEqual(self.gaps("--staged"), [])
        self.write("package-lock.json", lock % (1, "1.0.1"))
        self.assertIn("the packages of package-lock.json have", " ".join(self.gaps()))
        # Only a criterion about the scan is proven with it, not one whose evidence names it.
        self.set(
            "demo", "c1", "passed", "supply_chain.py --artifact dist found nothing"
        )
        self.assertIn("contract.py add demo --criterion", " ".join(self.gaps()))

    def test_a_new_copy_of_the_scan_does_not_outdate_the_checks(self):
        self.write("app.py", "x = 1\n")
        self.with_pipeline()
        commit_all(self.repo)
        self.new("demo", "works")
        self.set("demo", "c1", "passed")
        self.run_check("c2", "./scripts/check")
        self.assertEqual(self.gaps(), [])
        self.write("scripts/supply_chain.py", "KNOWN_BAD = {}  # --worktree, newer\n")
        report = self.report("demo")
        self.assertEqual((report["gaps"], report["warnings"]), ([], []))
        self.write("app.py", "x = 2\n")
        self.assertIn("files changed: app.py; repeat it", *self.gaps())

    def test_a_run_in_a_container_counts(self):
        for argv in (
            [
                "docker",
                "run",
                "--rm",
                "-v",
                "$PWD:/app",
                "composer:2",
                "sh",
                "scripts/check",
            ],
            ["sh", "-c", "docker compose run app sh scripts/check"],
            ["podman", "exec", "box", "sh", "./scripts/check"],
            ["docker", "run", "--rm", "node:22", "scripts/check"],
            ["sh", "scripts/check"],
        ):
            run = {"argv": argv, "exit": 0, "folder": "."}
            with self.subTest(argv=argv):
                self.assertTrue(contract.shows(run, "scripts/check", ()))
        # Inside the container the same rule holds: reading the script is no run.
        for argv in (
            ["docker", "build", "scripts/check"],
            ["docker", "run", "img", "cat", "scripts/check"],
            ["docker", "run", "img", "bash", "-n", "scripts/check"],
            ["docker", "run", "img", "shellcheck", "scripts/check"],
        ):
            run = {"argv": argv, "exit": 0, "folder": "."}
            with self.subTest(argv=argv):
                self.assertFalse(contract.shows(run, "scripts/check", ()))

    def takeover(self) -> None:
        """A finished takeover whose checks nobody proved: c2 is the proof."""
        self.write("app.py", "x = 1\n")
        self.with_pipeline()
        commit_all(self.repo)
        self.new("demo", "python3 ~/x/repo_scan.py --takeover finds nothing")
        self.set("demo", "c1", "passed")
        self.set("demo", "c2", "passed", "pipeline.py prove said OK")

    def listed(self) -> tuple[list[dict], str]:
        rows = json.loads(self.here("list", "--json")[1])["contracts"]
        return rows, self.here("list")[1]

    def row(self, *keys: str) -> dict:
        ((row,), _) = self.listed()
        return {key: row.get(key) for key in keys}

    def test_list_report_fails_names_the_first_gap(self):
        self.takeover()
        (row,), text = self.listed()
        state = ("finished", "done", "committed", "takeover")
        self.assertEqual(
            {key: row.get(key) for key in state},
            {"finished": True, "done": False, "committed": False, "takeover": "c1"},
        )
        self.assertTrue(row["gaps"][0].startswith(self.PROOF), row["gaps"])
        self.assertEqual(
            text, f"open  2/2  {row['path']}  Demo (report fails: {row['gaps'][0]})\n"
        )
        self.prove()
        (row,), text = self.listed()
        self.assertEqual((row["done"], row["finished"], row["gaps"]), (True, True, []))
        self.assertEqual(text, f"done  3/3  {row['path']}  Demo\n")
        # An unfinished one is open as before, with the gaps of its plan.
        self.set("demo", "c1", "pending")
        (row,), text = self.listed()
        self.assertEqual((row["done"], row["finished"]), (False, False))
        self.assertEqual(text, f"open  2/3  {row['path']}  Demo\n")

    def test_report_at_commit_ignores_uncommitted_work(self):
        self.takeover()
        self.prove()
        commit_all(self.repo)
        self.assertEqual(
            self.row("done", "committed"), {"done": True, "committed": True}
        )
        # The next task changes code, packages, a page, ENVIRONMENT.md and the checks.
        self.write("app.py", "x = 2\n")
        self.write("package.json", '{"dependencies": {"a": "1.0.0"}}\n')
        self.write("index.html", "<p>Shop</p>\n")
        self.write("ENVIRONMENT.md", "# Environment\n\nNode 22\n")
        self.write("scripts/check", f"{self.CHECK}: more\n", executable=True)
        self.assertEqual(
            self.row("done", "committed"), {"done": True, "committed": True}
        )
        self.assertEqual(self.report()["gaps"], [])
        # A contract that changes is judged as it is now.
        self.set("demo", "c1", "passed", "again")
        self.assertEqual(
            self.row("done", "committed"), {"done": False, "committed": False}
        )

    def test_report_at_commit_is_not_passed_by_uncommitted_work(self):
        self.takeover()
        commit_all(self.repo)
        (row,), _ = self.listed()
        self.assertEqual((row.get("committed"), row["done"]), (True, False))
        self.assertTrue(row["gaps"][0].startswith(self.PROOF), row["gaps"])
        # The next task declines the checks, which would end the proof in its files.
        self.write("ENVIRONMENT.md", "Not wanted: scripts/check\n")
        (row,), _ = self.listed()
        self.assertEqual((row.get("committed"), row["done"]), (True, False))
        self.assertTrue(row["gaps"][0].startswith(self.PROOF), row["gaps"])

    def test_report_at_commit_ignores_files_that_stayed_uncommitted(self):
        self.write("app.py", "x = 1\n")
        self.write("lib.py", "y = 1\n")
        self.with_pipeline()
        commit_all(self.repo)
        self.new("demo", "works")  # c2 is the project's own checks
        # Work of the user that this task leaves alone: never committed.
        self.write("notes.txt", "mine\n")
        self.write("lib.py", "y = 2\n")
        self.write("app.py", "x = 2\n")
        self.set("demo", "c1", "passed")
        self.run_check("c2", "./scripts/check")
        self.assertEqual(self.gaps(), [])
        git(self.repo, "add", "app.py", contract.CONTRACTS_DIR)
        git(self.repo, "commit", "-qm", "task")
        state = {"done": True, "committed": True}
        self.assertEqual(self.row("done", "committed"), state)
        self.write("notes.txt", "mine, later\n")
        self.write("lib.py", "y = 3\n")
        self.assertEqual(self.row("done", "committed"), state)
        self.assertEqual(self.gaps(), [])
        # A later commit is another task's.
        commit_all(self.repo)
        self.assertEqual(self.row("done", "committed"), state)

    def test_report_agrees_with_list_at_the_commit(self):
        self.write("ENVIRONMENT.md", "# Environment\n")
        self.write("Dockerfile", "FROM scratch\n")
        self.write("app.py", "x = 1\n")
        commit_all(self.repo)
        self.new("t", "app.py has X")
        self.write("app.py", "x = 2\n")
        self.set("t", "c1", "passed")
        commit_all(self.repo)
        head = git(self.repo, "rev-parse", "HEAD").strip()
        # The next task changes what the project runs on, without its commit.
        self.write("Dockerfile", "FROM alpine\n")
        (row,), _ = self.listed()
        code, out, _ = self.here("report", "t", "--json")
        report = json.loads(out)
        self.assertEqual((row["done"], report["ok"], code), (True, True, 0), report)
        self.assertEqual(report.get("at_commit"), head)
        self.assertIn(f"Judged at commit {head[:12]}, which", report["markdown"])
        # What is going to be committed is judged as it is.
        git(self.repo, "add", "-A")
        staged = self.report("t", "--staged")
        self.assertIsNone(staged["at_commit"])
        self.assertIn("Dockerfile changed, but not ENVIRONMENT.md", staged["gaps"][0])

    def test_report_agrees_with_list_when_it_fails(self):
        self.takeover()
        commit_all(self.repo)
        self.write("ENVIRONMENT.md", "Not wanted: scripts/check\n")
        (row,), _ = self.listed()
        report = self.report()
        self.assertEqual((row["done"], report["ok"]), (False, False))
        self.assertEqual(report["gaps"], row["gaps"])
        self.assertTrue(report["gaps"][0].startswith(self.PROOF), report["gaps"])

    def test_prune_keeps_failing_report_as_open(self):
        remote = self.tmp / "remote.git"
        git(self.tmp, "init", "-q", "--bare", str(remote))
        git(self.repo, "remote", "add", "origin", str(remote))
        self.takeover()
        commit_all(self.repo)
        git(self.repo, "push", "-q", "--no-verify", "-u", "origin", "main")
        later = FIXED_NOW + timedelta(days=15)
        code, out, _ = self.here("prune", "--json", now=later)
        data = json.loads(out)
        self.assertEqual((code, data["removed"], data["open"]), (0, [], 1))
        (kept,) = data["kept"]
        self.assertTrue(kept["reason"].startswith(f"report fails: {self.PROOF}"), kept)
        path = kept["path"]
        self.assertEqual([item["path"] for item in data["possibly_abandoned"]], [path])
        out = self.here("prune", "--dry-run")[1]
        self.assertIn(f"Kept {path}: report fails: {self.PROOF}", out)
        self.assertIn("Open contracts (never pruned): 1", out)
        self.assertTrue((self.repo / path).exists())
        # Proven, committed and pushed, it goes.
        self.prove()
        commit_all(self.repo)
        git(self.repo, "push", "-q", "--no-verify")
        data = json.loads(self.here("prune", "--json")[1])
        self.assertEqual((data["removed"], data["kept"], data["open"]), ([path], [], 0))

    def test_proof_criterion_exact_text_only(self):
        self.write("app.py", "x = 1\n")
        self.with_pipeline()
        commit_all(self.repo)
        path = self.new(
            "demo",
            "python3 ~/x/repo_scan.py --takeover finds nothing",
            "the README explains pipeline.py prove",
        )
        texts = [c["text"] for c in self.read(path)["criteria"]]
        self.assertEqual(texts[2:], [contract.PROOF_CRITERION])
        (gap,) = self.gaps()
        prove = "python3 ~/.prime/agent/skills/delivery-pipeline/pipeline.py prove"
        self.assertIn(f"run demo c3 -- {prove}`", gap)
        self.assertNotIn(f"run demo c2 -- {prove}", gap)
        # A plan that has it already gets no second one.
        exact = {"for": "r1", "text": contract.PROOF_CRITERION, "check": "prove"}
        takeover = {"for": "r1", "text": texts[0], "check": "scan"}
        plan = {"title": "T", "request": ["take it over"]}
        self.plan("new", "other", {**plan, "criteria": [takeover, exact]})
        other = self.read(self.repo / self.report("other")["path"])["criteria"]
        texts = [c["text"] for c in other]
        self.assertEqual(texts.count(contract.PROOF_CRITERION), 1, texts)

    def test_takeover_named_in_the_report_also_in_a_later_task(self):
        self.takeover()
        report = self.report()
        self.assertEqual(report.get("takeover"), "c1")
        self.assertIn(
            "Takeover: c1 names `repo_scan.py --takeover`, so the checks",
            report["markdown"],
        )
        self.prove()
        commit_all(self.repo)
        # A later task whose check is the scan of a takeover is one as well.
        scan = "python3 ~/.prime/agent/skills/agentic-code-qa/repo_scan.py --takeover"
        plan = {
            "title": "Follow-up",
            "request": ["keep it clean"],
            "criteria": [{"for": "r1", "text": "the scan is clean", "check": scan}],
        }
        self.assertEqual(self.plan("new", "later", plan)[0], 0)
        self.set("later", "c1", "passed", "the scan found nothing more")
        report = self.report("later")
        self.assertEqual(report.get("takeover"), "c1")
        self.assertTrue(report["gaps"][0].startswith(self.PROOF), report["gaps"])
        texts = [c["text"] for c in report["criteria"]]
        self.assertIn(contract.PROOF_CRITERION, texts)
        # Another task is none.
        self.new("plain", "works")
        report = self.report("plain")
        self.assertIsNone(report.get("takeover", "missing"))
        self.assertNotIn("Takeover:", report["markdown"])

    def test_npm_run_counts_for_the_script_that_it_starts(self):
        self.write(
            "package.json", '{"scripts": {"check": "scripts/check", "t": "x"}}\n'
        )
        run = {
            "argv": ["npm", "run", "check", "--", "--full"],
            "exit": 0,
            "folder": ".",
        }
        self.assertTrue(contract.shows(run, "scripts/check", ("--full",), self.repo))
        self.assertFalse(contract.shows(run, "scripts/check", ("--full",)))
        for argv in (["npm", "run", "t"], ["npm", "check"], ["npm", "run", "check"]):
            run["argv"] = argv
            self.assertFalse(
                contract.shows(run, "scripts/check", ("--full",), self.repo)
            )
        self.assertTrue(contract.shows(run, "scripts/check", (), self.repo))


class AfterCommitTests(Base):
    """Criteria that only a step after the commit can prove."""

    def setUp(self):
        super().setUp()
        init_repo(self.repo)
        self.write("app.py", "x = 1\n")
        commit_all(self.repo, "init")
        self.path = self.new("demo", "works")
        self.ok(
            "--repo",
            str(self.repo),
            "add",
            "demo",
            "--after-commit",
            "--criterion",
            "the release v1 exists",
        )
        self.write("app.py", "x = 2\n")
        self.set("demo", "c1", "passed")
        git(self.repo, "add", "-A")

    def test_they_stay_open_past_the_commit(self):
        self.assertEqual(self.read(self.path)["criteria"][1]["after"], "commit")
        staged = self.report("demo", "--staged")
        self.assertEqual((staged["ok"], staged["after_commit"]), (True, ["c2"]))
        self.assertIn(
            "**Done for the commit:** only what comes after it is open: c2 (pending).",
            staged["markdown"],
        )
        self.assertFalse(self.report()["ok"])
        git(self.repo, "commit", "-qm", "work")
        self.assertFalse(
            contract.changed_after_commit(contract.find_repo(self.repo), self.path.name)
        )
        self.set("demo", "c2", "passed", "the draft release has both files")
        self.assertTrue(self.report()["ok"])
        self.assertTrue(
            contract.changed_after_commit(contract.find_repo(self.repo), self.path.name)
        )
        self.ok("--repo", str(self.repo), "edit", "demo", "c1", "--text", "runs")
        self.assertFalse(
            contract.changed_after_commit(contract.find_repo(self.repo), self.path.name)
        )

    def test_the_next_task_does_not_reopen_them(self):
        git(self.repo, "commit", "-qm", "work")
        commit = git(self.repo, "rev-parse", "HEAD").strip()
        self.set("demo", "c2", "passed", "the draft release has both files")
        self.write("app.py", "x = 3\n")  # the next task
        report = self.report()
        self.assertEqual((report["ok"], report["at_commit"]), (True, commit))

    def test_a_blocked_part_does_not_stop_the_commit(self):
        plan = {
            "request": ["export", "import"],
            "criteria": [
                {"for": "r1", "text": "CSV export works", "check": "a test"},
                {"for": "r2", "text": "CSV import works", "check": "a test"},
            ],
        }
        self.plan("add", "demo", plan)
        self.set("demo", "c3", "passed")
        self.set("demo", "c4", "blocked", "needs a sample file of the user")
        git(self.repo, "add", "-A")
        staged = self.report("demo", "--staged")
        self.assertEqual(staged["open"], ["c4"])
        self.assertEqual((staged["ok"], staged["only_blocked"]), (False, True))

    def test_a_plan_can_name_them(self):
        plan = {
            "criteria": [
                {"for": "r1", "text": "pushed", "check": "git log", "after": "commit"}
            ],
            "request": ["push"],
        }
        self.plan("add", "demo", plan)
        self.assertEqual(self.read(self.path)["criteria"][2]["after"], "commit")
        plan["criteria"][0]["after"] = "push"
        code, _, err = self.plan("add", "demo", plan)
        self.assertEqual(code, 1)
        self.assertIn('"after": "commit"', err)


class SimilarTaskTests(Base):
    def setUp(self):
        super().setUp()
        init_repo(self.repo)
        self.write("app.py", "x = 1\n")
        commit_all(self.repo)

    def earlier(self, day: str, slug: str) -> str:
        """A finished task; its contract is deleted with the next one. The commit."""
        folder = self.repo / contract.CONTRACTS_DIR
        for old in folder.glob("*.json"):
            old.unlink()
        self.new(slug, now=datetime.fromisoformat(f"{day}T10:00:00+00:00"))
        with mock.patch.dict(os.environ, GIT_COMMITTER_DATE=f"{day}T11:00:00+00:00"):
            commit_all(self.repo, slug)
        return git(self.repo, "rev-parse", "--short", "HEAD").strip()

    def start(self, slug: str) -> tuple[list[dict], str]:
        """What `new` stores for next_step.py, and what it says."""
        code, _, err = self.here("new", slug, "--title", "T", "--criterion", "works")
        self.assertEqual(code, 0, err)
        (path,) = (self.repo / ".git" / contract.NEXT_DIR).glob(f"2026-12-25-{slug}.*")
        notes = [line for line in err.splitlines() if "tasks like this" in line]
        return json.loads(path.read_text())["similar"], "".join(notes)

    def test_a_task_that_came_twice_is_named_with_its_commits(self):
        first = self.earlier("2026-10-01", "update-dependencies")
        self.assertEqual(self.start("dependency-update"), ([], ""))
        second = self.earlier("2026-11-02", "update-npm-dependencies-2")
        similar, note = self.start("update-dependencies")
        self.assertEqual(
            similar,
            [
                {
                    "name": "2026-11-02-update-npm-dependencies-2.json",
                    "commit": second,
                },
                {"name": "2026-10-01-update-dependencies.json", "commit": first},
            ],
        )
        self.assertIn(f"2026-10-01-update-dependencies (`git show {first}`)", note)
        self.assertIn("make them a script", note)

    def test_contracts_that_are_not_committed_count_too(self):
        for day in ("2026-12-01", "2026-12-02"):
            now = datetime.fromisoformat(f"{day}T10:00:00+00:00")
            self.new(f"release-v1-{day[-1]}", now=now)
        similar, note = self.start("release-v1-3")
        self.assertEqual([item["commit"] for item in similar], ["", ""])
        self.assertIn("2026-12-02-release-v1-2, 2026-12-01-release-v1-1.", note)

    def test_parts_of_one_day_and_old_tasks_are_no_task_that_comes_back(self):
        self.earlier("2025-11-01", "release-v1-1")
        self.earlier("2026-12-20", "release-v1-2")
        self.earlier("2026-12-20", "release-v1-3")
        self.earlier("2026-12-25", "release-v1-4")
        self.assertEqual(self.start("release-v1-5"), ([], ""))

    def test_which_tasks_are_alike(self):
        for one, other, alike in (
            ("update-dependencies", "update-dependencies-2026-12", True),
            ("update-dependencies", "update-npm-dependencies", True),
            ("release-v1-2", "release-v2-0-1", True),
            ("release-2026-11-30", "release", True),
            ("add-customer-report-for-may", "add-customer-report-for-june", True),
            ("fix-login-error", "fix-logout-error", False),
            ("update-dependencies", "update-docs", False),
            ("release-v1-2", "release-notes-page", False),
            ("add-user-export", "add-order-export", False),
            # Only the number of the issue says what these are about.
            ("fix-1234", "fix-1240", False),
            ("app-18437", "app-18555", False),
            ("2026-1", "2026-2", False),
        ):
            earlier = [f"2026-0{month}-01-{other}.json" for month in (1, 2)]
            with (
                self.subTest(one=one, other=other),
                mock.patch.object(contract, "worktree_names", return_value=earlier),
            ):
                repo = contract.Repo(self.tmp, False)
                found = contract.similar_tasks(repo, one, "2026-12-25")
                self.assertEqual(len(found), 2 if alike else 0)

    def test_without_a_history(self):
        self.repo = init_repo(self.tmp / "fresh")
        self.assertEqual(self.start("release"), ([], ""))


class SkillExampleTests(Base):
    def test_the_plan_in_the_skill_is_accepted(self):
        init_repo(self.repo)
        text = (SCRIPT.parent / "SKILL.md").read_text(encoding="utf-8")
        plans = [
            block
            for block in re.findall(r"```json\n(.*?)```", text, re.S)
            if '"request"' in block
        ]
        self.assertEqual(len(plans), 1)
        code, _, err = self.plan("new", "demo", plans[0])
        self.assertEqual(code, 0, err)
        self.assertEqual(self.report()["gaps"], [])


class RunTests(Base):
    def setUp(self):
        super().setUp()
        init_repo(self.repo)
        self.write("app.py", "x = 1\n")
        commit_all(self.repo, "init")
        self.path = self.new("demo", "works", "tested", "third")
        self.log = self.tmp / "log"

    def run_check(self, ids: str, *command: str) -> tuple[int, str, str]:
        return self.here("run", "demo", ids, "--", *command)

    def logged(self, word: str, exit_code: int = 0) -> tuple[str, ...]:
        """A command that counts how often it ran."""
        script = f"echo {word} >> {shlex.quote(str(self.log))}; exit {exit_code}"
        return ("sh", "-c", script)

    def runs(self) -> list[str]:
        return self.log.read_text().split() if self.log.exists() else []

    def records(self) -> Path:
        return self.repo / ".git" / contract.RUNS_DIR / self.path.name

    def criterion(self, number: int) -> dict:
        return self.read(self.path)["criteria"][number - 1]

    def test_success_and_failure(self):
        code, out, err = self.run_check("c1, c3", "printf", r"%s\n", "--json", "--")
        self.assertEqual((code, err), (0, ""))
        evidence = (
            r"`printf '%s\n' --json --`: exit 0, 2026-12-25 10:00:00; whole output: "
            "./.git/prime-agent-output/2026-12-25-demo/c1-c3.log"
        )
        self.assertEqual(out, f"--json\n--\nc1, c3 passed: {evidence}\n")
        self.assertRegex(
            self.pointer, r"^python3 ~/\S+/next_step\.py --contract demo\n$"
        )
        self.here("report", "demo")  # goes into the final answer as it is
        self.assertEqual(self.pointer, "")
        for number in (1, 3):
            self.assertEqual(self.criterion(number)["status"], "passed")
            self.assertEqual(self.criterion(number)["evidence"], evidence)
        self.assertEqual(self.criterion(2)["status"], "pending")
        code, out, _ = self.run_check("c1", "sh", "-c", "echo no >&2; exit 7")
        self.assertEqual(code, 1)
        self.assertIn("no\nc1 failed: `sh -c 'echo no >&2; exit 7'`: exit 7,", out)
        self.assertEqual(self.criterion(1)["status"], "failed")

    def test_missing_command_and_signal_fail(self):
        code, out, _ = self.run_check("c1", "no-such-command -q")
        self.assertEqual(code, 1)
        self.assertIn("as separate words", out)
        self.assertIn("`'no-such-command -q'`: exit 127", self.criterion(1)["evidence"])
        (locked := self.tmp / "locked").mkdir(mode=0o000)
        path = f"{locked}{os.pathsep}{os.environ['PATH']}"
        with mock.patch.dict(os.environ, {"PATH": path}):
            out = self.run_check("c1", "no-such-command")[1]
        self.assertIn("there is no program 'no-such-command'", out)
        self.assertIn("exit 127", self.criterion(1)["evidence"])
        self.write("data.txt", "x")
        self.run_check("c1", "./data.txt")
        self.assertIn("exit 126", self.criterion(1)["evidence"])
        self.assertEqual(self.run_check("c1", "sh", "-c", "kill -9 $$")[0], 1)
        self.assertIn("ended by signal 9", self.criterion(1)["evidence"])

    def test_json(self):
        code, out, _ = self.here("--json", "run", "demo", "c2", "--", "printf", "hi")
        data = json.loads(out)
        self.assertEqual((code, data["ok"], data["warnings"]), (0, True, []))
        self.assertEqual(
            data["runs"],
            [
                {
                    "criteria": ["c2"],
                    "status": "passed",
                    "exit_code": 0,
                    "evidence": "`printf hi`: exit 0, 2026-12-25 10:00:00; whole "
                    "output: ./.git/prime-agent-output/2026-12-25-demo/c2.log",
                    "output": "hi",
                }
            ],
        )

    def test_no_shell_and_the_given_folder(self):
        self.write("sub/marker", "")
        code, out, _ = self.cli(
            "--repo",
            str(self.repo / "sub"),
            "run",
            "demo",
            "c1",
            "--",
            "sh",
            "-c",
            'ls; printf "$1"',
            "sh",
            "$HOME; `id`",
        )
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("marker\n$HOME; `id`\n"), out)
        self.assertIn(" in sub: exit 0", self.criterion(1)["evidence"])

    def test_current_folder_is_the_default_and_there_is_no_input(self):
        folder = self.write("sub/marker", "").parent
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "run", "demo", "c1", "--"]
            + ["sh", "-c", "ls && cat"],
            input="typed\n",
            cwd=folder,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(
            proc.stdout.startswith("marker\nc1 passed: `sh -c 'ls && cat'`")
        )
        self.assertIn(" in sub: exit 0", proc.stdout)

    def test_only_the_last_lines_are_shown(self):
        _, out, _ = self.run_check("c1", "seq", "100")
        self.assertEqual(
            out.splitlines()[:-1],
            ["(last 40 lines)", *(str(n) for n in range(61, 101))],
        )
        one_line = "head -c 300000 /dev/zero | tr '\\0' x"
        _, out, _ = self.run_check("c1", "bash", "-o", "pipefail", "-c", one_line)
        self.assertLess(len(out), contract.OUTPUT_BYTES + 1000)

    def test_the_whole_output_stays_in_the_file_that_the_evidence_names(self):
        self.run_check("c1", "seq", "100")
        evidence = self.criterion(1)["evidence"]
        self.assertTrue(contract.RUN_EVIDENCE_RE.fullmatch(evidence), evidence)
        path = evidence.partition("; whole output: ")[2]
        self.assertEqual(path, "./.git/prime-agent-output/2026-12-25-demo/c1.log")
        kept = self.repo / path
        self.assertEqual(kept.read_text().split(), [str(n) for n in range(1, 101)])
        self.assertEqual(stat.S_IMODE(kept.stat().st_mode), 0o600)
        status = git(self.repo, "status", "--porcelain", "--ignored", "-uall")
        self.assertEqual(status, f"?? {contract.CONTRACTS_DIR}/{self.path.name}\n")

    def test_a_background_process_does_not_hang_it(self):
        start = time.monotonic()
        code, out, _ = self.run_check("c1", "sh", "-c", "sleep 20 & echo ready")
        self.assertLess(time.monotonic() - start, 15)
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("ready\n"))

    def test_evidence_names_no_folder_of_this_computer_and_stays_short(self):
        self.run_check(
            "c1",
            "printf",
            f"{self.repo}/app.py",
            f"--root={self.repo}",
            f"{self.home}/x",
            f"-I{self.home}/include",
            "/home/site/wwwroot",
            r"C:\Users\anna\z",
            "two\nlines",
        )
        self.assertEqual(
            self.criterion(1)["evidence"],
            r"`printf ./app.py --root=. ~/x -I~/include /home/site/wwwroot "
            r"'C:\Users\anna\z' 'two lines'`: exit 0, 2026-12-25 10:00:00; whole "
            "output: ./.git/prime-agent-output/2026-12-25-demo/c1.log",
        )
        self.assertNotIn(str(self.tmp), self.path.read_text(encoding="utf-8"))
        self.run_check("c1", "printf", "x" * 5000)
        evidence = self.criterion(1)["evidence"]
        self.assertLessEqual(len(evidence), contract.TEXT_MAX)
        self.assertIn("...`: exit 0", evidence)

    def test_the_report_has_the_whole_command_that_the_evidence_cuts(self):
        script = f"cd {self.home}\n# {'x' * 200}\necho '```' \x1b[0m; exit 0"
        self.run_check("c1,c3", "sh", "-c", script)
        self.run_check("c2", "printf", "short")
        self.assertNotIn("exit 0'", self.path.read_text(encoding="utf-8"))
        report = self.report()
        quoted = shlex.quote(script.replace(str(self.home), "~").replace("\x1b", " "))
        whole = f"The whole command of c1, c3:\n\n````\nsh -c {quoted}\n````\n"
        self.assertIn(f"\n\n{whole}\n**Done:** all 3", report["markdown"])
        self.assertEqual(report["markdown"].count("whole command"), 1)
        self.assertNotIn("whole command", self.here("report", "demo", "--short")[1])
        # From a folder below the root, and also when the check failed.
        folder = str(self.write("sub/x.py", "").parent)
        long = ("sh", "-c", f"exit 3 # {'y' * 200}")
        self.cli("--repo", folder, "run", "demo", "c2", "--", *long)
        self.assertIn(
            f"The whole command of c2 in sub:\n\n```\n{shlex.join(long)}\n```\n",
            self.report()["markdown"],
        )
        # The committed file has only the short line, so another clone cannot show it.
        shutil.rmtree(self.records().parent)
        self.assertNotIn("whole command", self.report()["markdown"])

    def test_the_whole_command_works_when_it_is_copied(self):
        self.write("a/b/x.py", "")
        script = f"cat {self.repo}/app.py | grep -c '\t*x' # {'y' * 200}"
        folder = str(self.repo / "a/b")
        self.cli("--repo", folder, "run", "demo", "c1", "--", "sh", "-c", script)
        evidence = self.criterion(1)["evidence"]
        self.assertIn("`sh -c 'cat ../../app.py | grep -c", evidence)
        whole = shlex.quote(script.replace(str(self.repo), "../.."))
        self.assertIn(f"\n```\nsh -c {whole}\n```\n", self.report()["markdown"])

    def test_a_password_behind_the_cut_is_not_shown(self):
        for command, shown in (
            ("mysql -u root -pabc -e x", False),
            ("sqlcmd -S h -P 'P@ss'", False),
            ("sshpass -p abc ssh h", False),
            ("az login --service-principal -u x -p abc", False),
            ("PGPASSWORD=abc psql", False),
            ("tool --password abc", False),
            ('mysql -p"$PW" -P 3306 -e x', True),
            ("PGPASSWORD=$PW psql --password-file x", True),
            ("mkdir -p x; tar -pxf y; git log -p; docker run -p 80:80 mysql:8", True),
            ("docker run --name mysql -p 127.0.0.1:3306:3306 x", True),
        ):
            with self.subTest(command=command):
                script = f": {'x' * 200}; exit 0; {command}"
                self.assertEqual(self.run_check("c1", "sh", "-c", script)[0], 0)
                self.assertIn("xxx...`: exit 0", self.criterion(1)["evidence"])
                markdown = self.report()["markdown"]
                self.assertEqual("whole command" in markdown, shown)
        # An earlier version accepted this one.
        record = json.loads(self.records().read_text())
        secret = "AccountKey=" + "abc123" * 8
        record["c1"]["argv"][-1] += f"; : '{secret}'"
        self.records().write_text(json.dumps(record))
        self.assertEqual(self.report()["proofs"], {"c1": "ran"})
        self.assertNotIn(secret, self.report()["markdown"])

    def test_a_long_path_does_not_hide_the_check(self):
        path = f"{self.home}/bin:/mnt/c/Program Files/x{':/a/b' * 60}:/usr/bin:/bin"
        self.run_check("c1", "env", f"PATH={path}", "test", "check")
        start = "~/bin:/mnt/c/Program Files/x:"
        self.assertRegex(
            self.criterion(1)["evidence"],
            rf"^`env 'PATH={start}[/ab:]*\.\.\.' test check`: exit 0",
        )
        self.assertIn(
            f"env 'PATH={path}' test".replace(str(self.home), "~"),
            self.report()["markdown"],
        )
        path = path.replace(" ", "")
        script = f"export PATH=/usr/bin:/bin:{path}; test check"
        self.run_check("c1", "sh", "-c", script)
        self.assertRegex(
            self.criterion(1)["evidence"],
            r"^`sh -c 'export PATH=/usr/bin:/bin:\S+\.\.\.; test check'`: exit 0",
        )
        self.run_check("c1", "env", "PATH=/usr/bin:/bin", "test", "1")
        self.assertIn("`env PATH=/usr/bin:/bin test 1`", self.criterion(1)["evidence"])
        self.assertNotIn("whole command", self.report()["markdown"])

    def test_refused_commands_do_not_run(self):
        before = self.path.read_bytes()
        secret = "ghp_" + "a1" * 18
        for args, message in (
            (("c1", *self.logged("x"), secret), "contains a secret"),
            (("c1", *self.logged("x"), "--token", "abc123" * 3), "contains a secret"),
            (
                ("c1", "sh", "-c", f"{self.logged('x')[2]} --password {'abc123' * 3}"),
                "contains a secret",
            ),
            (
                ("c1", *self.logged("x"), "-d", f'{{"token": "{"abc123" * 3}"}}'),
                "contains a secret",
            ),
            (("c1,c9", *self.logged("x")), "no criterion 'c9'"),
            (("", *self.logged("x")), None),
        ):
            with self.subTest(message=message):
                if message is None:
                    with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                        self.run_check(*args)
                    continue
                code, out, err = self.run_check(*args)
                self.assertEqual((code, out), (1, ""))
                self.assertIn(message, err)
                self.assertNotIn(secret, err)
        self.assertEqual(self.runs(), [])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.records().exists())

    def test_a_command_that_hides_a_failure_does_not_run(self):
        before = self.path.read_bytes()
        for command, found in (
            ("true", "true"),
            ("env A=1 /bin/true", "true"),
            ("echo done", "echo"),
            ("sh -c :", ":"),
            ("bash -c 'pytest -q 2>&1 | tail -5'", "| tail"),
            ("bash -lc 'pytest | tee log.txt'", "| tee"),
            ("bash -c 'pytest | grep -v x | head -3 && echo ok'", "| head"),
            ("bash -c 'for f in *; do t $f; done | LC_ALL=C sort'", "| sort"),
            ("bash -c '(cd web && npm test) |& cat'", "| cat"),
            ("timeout 9 bash -ec 'npm ci; npm test | tail'", "| tail"),
            ("env A=1 sh -c 'pytest || true'", "|| true"),
            ("sh -c 'set -e; pytest || :'", "|| :"),
            ("sh -c 'test -f x && echo yes || echo no >&2'", "|| echo"),
            ("sh -c 'pytest; true'", "; true"),
            ("sh -c 'pytest > log; tail -5 log'", "; tail"),
            ("sh -c 'pytest > log 2>&1\\ncat log'", "; cat"),
            ("sh -c 'pytest; echo exit=$?'", "; echo"),
            ("sh -c 'pytest\nx=$(date; exit)\necho \"exit $?\" # end'", "; echo"),
        ):
            command = command.replace("\\n", "\n")
            with self.subTest(command=command):
                code, out, err = self.run_check("c1", *shlex.split(command))
                self.assertEqual((code, out), (1, ""))
                self.assertIn(f"not run, because `{found}` ends with exit code 0", err)
        self.assertEqual(self.path.read_bytes(), before)
        _, _, err = self.run_check("c1", "sh", "-c", "pytest | tail")
        self.assertIn("only the last 40 lines of the output are shown anyway", err)
        self.assertIn("bash -o pipefail -c", err)

    def test_a_command_that_can_fail_runs(self):
        for command in (
            "pytest -k 'true | tail'",
            "sh tests/run.sh | true",
            "bash -c 'pytest'",
            "bash -c 'pytest | grep -q passed'",
            "bash -c \"pytest | awk '/FAILED/{exit 1}'\"",
            "bash -c 'sort names | sort -c'",
            "bash -c \"cat log | sed '/FAILED/q1'\"",
            "bash -o pipefail -c 'pytest | tail'",
            "bash -euo pipefail -c 'pytest | tail'",
            "bash -c 'set -o pipefail; pytest | tee log'",
            "bash -c 'pytest | tee log; exit ${PIPESTATUS[0]}'",
            "bash -c 'pytest | tee log; grep -q passed log'",
            "sh -c 'pytest && echo done'",
            "sh -c 'pytest || exit 1; echo done'",
            "sh -c 'set -e; pytest; echo done'",
            "sh -c 'set -eu\npytest\necho done'",
            "bash -ec 'pytest; echo done'",
            "bash -o errexit -c 'pytest; echo done'",
            "sh -c 'if grep -r TODO src; then false; else echo none; fi'",
            "sh -c 'pytest || { echo failed; false; }'",
            "sh -c 'test \"$(git tag | tail -1)\" = v1'",
            "sh -c 'grep \"a; true\" file'",
            "sh -c 'grep a\\|tail file'",
            "sh -c 'cat file'",
            "sh -c 'pytest > log && tail -5 log'",
            "sh -c 'pytest > log; code=$?; tail log; exit $code'",
            "sh -c 'cat a > b; sort b > c'",
            "sh -c 'sort a > b; sort -c b'",
            "sh -c 'case $x in y) exit 1;; esac; echo done'",
            "sh -c 'case $(cat v) in 1) exit 1;; esac; echo done'",
            "sh -c 'pytest > log || { tail log; exit 1; }; cat log'",
            "sh -c 'echo text > /dev/full'",
            "sh -c 'python3 - <<X\nimport app; true\nX\n'",
            "sh -c '# only a comment'",
            "env -i",
            "bash script.sh",
            "bash",
        ):
            command = command.replace("\\n", "\n")
            with self.subTest(command=command):
                contract.refuse_hidden_failure(shlex.split(command))

    def test_a_folder_outside_the_repository_is_refused(self):
        redirect = {
            "GIT_DIR": str(self.repo / ".git"),
            "GIT_WORK_TREE": str(self.repo),
        }
        with mock.patch.dict(os.environ, redirect):
            code, _, err = self.cli(
                "--repo", str(self.home), "run", "demo", "c1", "--", *self.logged("x")
            )
        self.assertEqual(code, 1)
        self.assertIn("is outside the repository", err)
        self.assertEqual(self.runs(), [])

    def test_an_interrupted_check_changes_nothing(self):
        self.run_check("c1", "test", "1")
        before = self.path.read_bytes()
        # A shell starts background jobs with this signal ignored; undo that.
        handler = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, handler)
        process = subprocess.Popen(
            [sys.executable, "-B", str(SCRIPT), "--repo", str(self.repo)]
            + ["run", "demo", "c1", "--", "sh", "-c"]
            + [f"echo early; touch {shlex.quote(str(self.log))}; exec sleep 60"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        while process.poll() is None and not self.log.exists():
            time.sleep(0.02)
        process.send_signal(signal.SIGINT)
        out, err = process.communicate(timeout=30)
        self.assertEqual((process.returncode, out), (1, ""))
        self.assertIn("interrupted; its criteria are unchanged. Last output:", err)
        self.assertTrue(err.endswith("\nearly\n"), err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(self.path.read_bytes(), before)

    def test_details_stay_in_the_git_directory(self):
        self.write("app.py", "x = 2\n")
        self.write("new.py", "")
        self.run_check("c1", "test", str(self.home))
        self.assertEqual(set(self.criterion(1)), {"id", "text", "status", "evidence"})
        record = json.loads(self.records().read_text())["c1"]
        self.assertEqual(set(record), {*contract.RUN_KEYS, "seconds"})
        self.assertEqual(record["argv"], ["test", str(self.home)])
        self.assertEqual(record["head"], git(self.repo, "rev-parse", "HEAD").strip())
        # The contract itself is not one of the tested files.
        self.assertEqual(
            record["files"],
            {
                "app.py": git(self.repo, "hash-object", "app.py").strip(),
                "new.py": git(self.repo, "hash-object", "new.py").strip(),
            },
        )
        status = git(self.repo, "status", "--porcelain", "-uall")
        self.assertNotIn(contract.RUNS_DIR, status)

    def test_a_file_that_changed_during_the_run_is_not_proven(self):
        """The check read app.py, and then somebody broke it while it still ran."""
        self.write("app.py", "x = 2\n")
        tested = git(self.repo, "hash-object", "app.py").strip()
        code, _, err = self.run_check(
            "c1", "sh", "-c", "grep -q 2 app.py && echo broken > app.py"
        )
        self.assertEqual(code, 0)
        self.assertIn("warning: app.py changed while the check of c1 ran", err)
        record = json.loads(self.records().read_text())["c1"]
        self.assertEqual(record["files"], {"app.py": tested})
        self.assertEqual(list(record["changed"]), ["app.py"])
        (gap,) = self.report()["gaps"]
        self.assertIn("c1 was proven before these files changed: app.py;", gap)
        code, out, _ = self.here("run", "demo", "--again")
        self.assertEqual(code, 1)
        self.assertIn("c1 failed", out)
        # As it was tested, it is proven again.
        self.write("app.py", "x = 2\n")
        self.run_check("c1", "sh", "-c", "grep -q 2 app.py")
        self.assertEqual(self.report()["gaps"], [])

    def test_a_file_put_back_after_the_run_is_not_proven_either(self):
        """A stash or a branch switch during the run: the check saw other files."""
        self.write("app.py", "x = 2\n")
        stash = "git -c user.name=t -c user.email=t@example.invalid stash -q"
        code, _, err = self.run_check("c1", "sh", "-c", stash)
        self.assertEqual(code, 0)
        self.assertIn("warning: app.py changed while the check of c1 ran", err)
        git(self.repo, "stash", "pop", "-q")
        self.assertIn("files changed: app.py;", self.report()["gaps"][0])

    def test_new_source_code_that_changed_during_a_run_is_not_proven(self):
        """It is untracked until it is staged, and no output of the check."""
        self.write("new.py", "x = 2\n")
        self.run_check("c1", "test", "-e", "new.py")
        for path, text in (("new.py", "broken"), ("later.py", "y")):
            with self.subTest(path=path):
                _, _, err = self.run_check("c2", "sh", "-c", f"echo {text} > {path}")
                self.assertIn(f"warning: {path} changed while the check of c2", err)
                gaps = "\n".join(self.report()["gaps"])
                self.assertRegex(gaps, rf"c1\b.* files changed: .*{path}")
                self.assertRegex(gaps, rf"c2\b.* files changed: .*{path}")
        code, out, _ = self.here("run", "demo", "--again")
        self.assertEqual(code, 0, out)

    def test_a_formatter_that_rewrites_a_tracked_file_passes_at_the_repeat(self):
        self.write("app.py", "x=2\n")
        self.run_check("c1", "sh", "-c", "echo 'x = 2' > app.py")
        self.assertIn("files changed: app.py;", self.report()["gaps"][0])
        code, _, err = self.here("run", "demo", "--again")
        self.assertEqual(code, 0)
        self.assertNotIn("changed while", err)
        self.assertEqual(self.report()["gaps"], [])

    def test_a_report_that_a_check_writes_or_removes_outdates_nothing(self):
        self.write("old.xml", "from before")
        code, _, err = self.run_check("c1", "sh", "-c", "rm old.xml; date > new.xml")
        self.assertEqual((code, err), (0, ""))
        record = json.loads(self.records().read_text())["c1"]
        self.assertEqual(record["wrote"], ["new.xml", "old.xml"])
        self.assertNotIn("changed", record)
        self.assertEqual(self.report()["gaps"], [])
        self.write("new.xml", "by hand")
        self.assertIn("files changed: new.xml;", self.report()["gaps"][0])

    def test_a_commit_during_the_run_keeps_the_proof_of_the_same_files(self):
        self.write("app.py", "x = 2\n")
        self.write("new.py", "")
        commit = (
            "git add app.py new.py && git -c commit.gpgsign=false commit -qm during"
        )
        for command, gaps in ((commit, 0), (f"echo y > app.py && {commit}", 1)):
            with self.subTest(command=command):
                before = git(self.repo, "rev-parse", "HEAD")
                code, out, err = self.run_check("c1", "sh", "-c", command)
                self.assertEqual(code, 0, out + err)
                self.assertNotEqual(git(self.repo, "rev-parse", "HEAD"), before)
                self.assertEqual(len(self.report()["gaps"]), gaps)
                self.assertEqual("app.py changed while" in err, bool(gaps))

    def test_what_changes_beside_the_globs_of_the_check_is_no_warning(self):
        write = ("--", "sh", "-c", "echo 'x = 3' > app.py")
        _, _, err = self.here("run", "demo", "c1", "--reads", "docs/*", *write)
        self.assertEqual(err, "")
        self.assertEqual(self.report()["gaps"], [])

    def test_result_survives_when_the_details_cannot_be_stored(self):
        (self.repo / ".git" / contract.RUNS_DIR).write_text("in the way")
        code, _, err = self.run_check("c1", "test", "1")
        self.assertEqual(code, 0)
        self.assertIn("later changes to the tested files will not be noticed", err)
        self.assertEqual(self.criterion(1)["status"], "passed")
        self.assertEqual(self.report()["proofs"], {})

    def test_a_contract_that_disappears_during_the_run_is_reported(self):
        code, _, err = self.run_check("c1", "rm", "-r", ".prime")
        self.assertEqual(code, 1)
        self.assertIn("exit 0", err)
        self.assertIn("the result was not stored", err)

    def test_outside_git_nothing_is_stored(self):
        self.repo = self.tmp / "plain"
        self.repo.mkdir()
        self.new("demo", "works")
        code, _, err = self.run_check("c1", "test", "1")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([p.name for p in self.repo.iterdir()], [".prime"])
        report = self.report()
        self.assertEqual((report["ok"], report["proofs"]), (True, {}))
        self.assertEqual(self.here("run", "demo", "--again")[1], "Nothing to repeat.\n")

    def test_again_repeats_failed_and_outdated_commands_once(self):
        self.run_check("c1,c2", *self.logged("a"))
        self.run_check("c3", *self.logged("b", 1))
        later = FIXED_NOW + timedelta(hours=1)
        code, out, _ = self.here("run", "demo", "--again", now=later)
        self.assertEqual(code, 1)
        self.assertEqual(self.runs(), ["a", "b", "b"])
        self.assertIn("c3 failed", out)
        self.write("app.py", "x = 2\n")
        code, out, _ = self.here("run", "demo", "--again", now=later)
        self.assertEqual(code, 1)
        self.assertEqual(self.runs()[3:], ["a", "b"])
        self.assertIn("c1, c2 passed", out)
        self.assertIn("11:00", self.criterion(2)["evidence"])
        self.assertEqual(self.report()["warnings"], [])

    def test_one_command_counts_for_every_criterion_that_it_proves(self):
        later = FIXED_NOW + timedelta(hours=1)
        self.run_check("c1", *self.logged("a"))
        # The same command for another criterion runs and counts for both.
        self.here("run", "demo", "c2", "--", *self.logged("a"), now=later)
        self.assertEqual(self.runs(), ["a", "a"])
        self.assertIn("11:00", self.criterion(1)["evidence"])
        self.assertEqual(self.criterion(2)["evidence"], self.criterion(1)["evidence"])
        self.assertEqual(self.report()["proofs"], {"c1": "ran", "c2": "ran"})
        # So it does after a change, and in another folder.
        self.write("app.py", "x = 2\n")
        self.run_check("c3", *self.logged("a"))
        self.assertEqual(self.runs(), ["a"] * 3)
        self.assertEqual(self.report()["warnings"], [])
        folder = str(self.write("sub/x.py", "").parent)
        self.cli("--repo", folder, "run", "demo", "c2", "--", *self.logged("a"))
        self.assertEqual(self.runs(), ["a"] * 4)
        # A failure is one for all criteria.
        self.run_check("c1", *self.logged("b", 1))
        self.run_check("c3", *self.logged("b", 1))
        self.assertEqual(self.runs()[-2:], ["b", "b"])
        self.assertEqual(self.criterion(1)["status"], "failed")

    def test_again_names_open_criteria_that_it_does_not_repeat(self):
        self.run_check("c1", *self.logged("a"))
        self.set("demo", "c3", "blocked", "needs an account")
        self.ok("--repo", str(self.repo), "set", "demo", "c1", "pending")
        code, out, err = self.here("run", "demo", "--again")
        self.assertEqual((code, out), (0, "Nothing to repeat.\n"))
        self.assertEqual(
            err,
            "warning: not repeated, because `run` has no current result for them: "
            "c1 (pending), c2 (pending); give their command with "
            "`contract.py run demo IDS -- COMMAND`\n",
        )
        self.run_check("c1", *self.logged("a"))
        self.set("demo", "c2", "passed", "looked at it")
        self.assertEqual(
            self.here("run", "demo", "--again"), (0, "Nothing to repeat.\n", "")
        )
        self.assertEqual(self.runs(), ["a", "a"])

    def test_again_repeats_a_command_in_each_of_its_folders(self):
        for number, folder in ((1, "a"), (2, "b")):
            self.write(f"{folder}/marker-{folder}", "")
            place = ("--repo", str(self.repo / folder))
            self.assertEqual(
                self.cli(*place, "run", "demo", f"c{number}", "--", "ls")[0], 0
            )
        self.write("app.py", "x = 2\n")
        _, out, _ = self.here("run", "demo", "--again")
        self.assertIn("marker-a\nc1 passed: `ls` in a:", out)
        self.assertIn("marker-b\nc2 passed: `ls` in b:", out)

    def test_again_says_that_the_folder_is_gone(self):
        folder = self.write("sub/marker", "").parent
        self.cli("--repo", str(folder), "run", "demo", "c1", "--", "ls")
        shutil.rmtree(folder)
        code, out, _ = self.here("run", "demo", "--again")
        self.assertEqual(code, 1)
        self.assertIn(f"the folder of this check no longer exists: {folder}\n", out)
        self.assertNotIn("as separate words", out)
        self.assertEqual(self.criterion(1)["status"], "failed")

    def test_again_uses_the_recorded_folder(self):
        self.write("sub/marker", "")
        args = ("--repo", str(self.repo / "sub"), "run", "demo", "c1", "--", "ls")
        self.assertEqual(self.cli(*args)[0], 0)
        self.write("sub/other", "")
        code, out, _ = self.here("run", "demo", "--again")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("marker\nother\n"), out)

    def test_again_runs_only_what_the_local_record_says(self):
        self.run_check("c1", *self.logged("a", 1))
        self.run_check("c2", *self.logged("b", 1))
        self.set("demo", "c1", "passed", "checked by hand")
        self.here("run", "demo", "--again")
        self.assertEqual(self.runs(), ["a", "b", "b"])
        # A contract from somebody else: its text looks like a run, but is not one.
        data = self.read(self.path)
        data["criteria"][2].update(
            status="failed",
            evidence=f"`touch {self.repo.name}`: exit 1, 2026-12-25 10:00:00",
        )
        self.path.write_text(json.dumps(data), encoding="utf-8")
        self.records().unlink()
        self.assertEqual(self.here("run", "demo", "--again")[1], "Nothing to repeat.\n")

    def test_damaged_records_are_ignored(self):
        self.run_check("c1", "test", "1")
        for text in ("{", "[]", '{"c1": 1}', '{"c1": {"argv": ["true"]}}'):
            self.records().write_text(text)
            with self.subTest(text=text):
                report = self.report()
                self.assertEqual((report["proofs"], report["warnings"]), ({}, []))

    def again(self, path: str, exit_code: int = 0) -> str:
        """Repeat outdated checks with this PATH; returns what is said before them."""
        seen = []

        def execute(argv, folder, env, keep):
            seen.append(sys.stderr.getvalue())
            return exit_code, ""

        self.write("app.py", f"x = {time.monotonic_ns()}\n")
        with mock.patch.object(contract, "execute", execute):
            with mock.patch.dict(os.environ, PATH=path):
                _, out, err = self.here("run", "demo", "--again", "--json")
        stored = [w for w in json.loads(out)["warnings"] if "PATH" in w]
        self.assertEqual("".join(stored), seen[0].strip())
        self.assertEqual(err, seen[0])
        return seen[0]

    def test_again_warns_before_it_runs_with_another_path(self):
        path = os.environ["PATH"]
        (self.tmp / "bin").mkdir()
        other = f"{self.tmp}/bin:{path}"
        self.run_check("c1,c3", "test", "1")
        self.run_check("c2", "test", "too")
        self.assertEqual(self.again(path), "")
        expected = (
            "warning: c1, c3, c2: PATH has changed since the check was given or last "
            "passed, so other programs can answer; does it depend on that? Then put "
            "the right one into the command: `contract.py run demo IDS -- env "
            "PATH=... COMMAND`\n"
        )
        # Only a check that passes makes this PATH the right one.
        self.assertEqual(self.again(other, 1), expected)
        self.assertEqual(self.again(other), expected)
        self.assertEqual(self.again(other), "")
        with mock.patch.dict(os.environ, PATH=path):
            self.run_check("c1,c2,c3", "test", "1")
        self.assertEqual(self.again(path), "")
        # Without --json it is not repeated at the end.
        self.write("app.py", "x = 2\n")
        with mock.patch.dict(os.environ, PATH=other):
            _, _, err = self.here("run", "demo", "--again")
        self.assertEqual(err, expected.replace("c1, c3, c2", "c1, c2, c3"))
        self.assertEqual(self.again(path).count("PATH has changed"), 1)
        # Only commands that run are named.
        with mock.patch.dict(os.environ, PATH=path):
            self.assertEqual(self.here("run", "demo", "--again")[2], "")

    def test_a_path_that_finds_the_same_programs_does_not_warn(self):
        path = os.environ["PATH"]
        self.run_check("c1", "test", "1")
        first = path.partition(":")[0]
        self.assertEqual(self.again(f"{self.tmp}/missing:{path}:{first}"), "")
        # A command that sets it does not depend on the one of the session.
        for command in (
            ("env", f"PATH={path}"),
            ("/usr/bin/env", "-i", f"PATH={path}"),
            ("sh", "-c", f"export PATH={path}; test 1"),
            ("timeout", "9", "/bin/bash", "-ec", f"PATH={path} test 1"),
        ):
            self.run_check("c1", *command, "test", "1")
            self.assertEqual(self.again(f"{path}:{self.tmp}"), "")
        # Another program that is given such a word does, and so does another variable.
        for command in (("printf", "PATH=x"), ("sh", "-c", "PYTHONPATH=x test 1")):
            with mock.patch.dict(os.environ, PATH=path):
                self.run_check("c1", *command)
            self.assertIn("c1: PATH has changed", self.again(f"{path}:{self.tmp}"))

    def test_run_reads_only_the_files_it_names(self):
        reads = ("--reads", "docs/*", "--reads", "*.cfg")
        code, out, err = self.here("run", "demo", "c1", *reads, "--", *self.logged("a"))
        self.assertEqual(code, 0, out + err)
        record = json.loads(self.records().read_text())["c1"]
        self.assertEqual(record["reads"], ["docs/*", "*.cfg"])
        self.assertIn(
            "| c1 | passed (ran, reads only: docs/* *.cfg) |", self.report()["markdown"]
        )
        # Code that it does not read outdates nothing.
        self.write("app.py", "x = 2\n")
        self.assertEqual((self.report()["gaps"], self.report()["warnings"]), ([], []))
        self.assertEqual(self.here("run", "demo", "--again")[1], "Nothing to repeat.\n")
        # Documentation that it reads does, and --again keeps the globs.
        self.write("docs/a/guide.md", "new\n")
        (gap,) = self.report()["gaps"]
        self.assertTrue(
            gap.startswith("c1 was proven before these files changed: docs/a/")
        )
        self.assertEqual(self.here("run", "demo", "--again")[0], 0)
        self.assertEqual(self.runs(), ["a", "a"])
        self.assertEqual(
            json.loads(self.records().read_text())["c1"]["reads"], [*reads[1::2]]
        )
        self.assertEqual(self.report()["gaps"], [])

    def test_run_reads_is_refused_for_the_checks_and_their_proofs(self):
        self.write("scripts/check", "#!/bin/sh\nexit 0\n", executable=True)
        pipeline = self.write("tools/pipeline.py", "")
        self.ok(
            "--repo",
            str(self.repo),
            "add",
            "demo",
            "--criterion",
            contract.CHECK_CRITERION,
            "--criterion",
            contract.PROOF_CRITERION,
        )
        for ids, command, refused in (
            ("c4", ("test", "1"), "--reads is not for c4: the project's checks"),
            ("c5", ("test", "1"), "--reads is not for c5"),
            ("c1", ("./scripts/check",), "a command that runs scripts/check"),
            ("c1", ("python3", str(pipeline), "prove"), "runs pipeline.py"),
            ("c1", ("test", "1"), "'../x': give a glob of paths"),
        ):
            glob = "../x" if "glob" in refused else "docs/*"
            code, _, err = self.here(
                "run", "demo", ids, "--reads", glob, "--", *command
            )
            with self.subTest(refused=refused):
                self.assertEqual(code, 1)
                self.assertIn(refused, err)
        self.assertFalse(self.records().exists())
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            self.here("run", "demo", "--again", "--reads", "docs/*")
        # The same command counts for each criterion that it proved, so for c4 too.
        self.assertEqual(self.run_check("c4", "test", "1")[0], 0)
        code, _, err = self.here("run", "demo", "c1", "--reads", "x", "--", "test", "1")
        self.assertEqual(code, 1)
        self.assertIn("--reads is not for c4", err)

    def test_run_names_its_contract_to_the_command(self):
        check = f'test "${contract.CONTRACT_ENV}" = {shlex.quote(str(self.path))}'
        self.assertEqual(self.run_check("c1", "sh", "-c", check)[0], 0)

    def test_records_of_an_older_version_count_without_the_path(self):
        self.run_check("c1", "test", "1")
        data = json.loads(self.records().read_text())
        self.assertRegex(data["c1"].pop("path_hash"), r"^[0-9a-f]{16}$")
        self.records().write_text(json.dumps(data))
        self.assertEqual(self.report()["proofs"], {"c1": "ran"})
        self.assertEqual(self.again(f"{os.environ['PATH']}:{self.tmp}"), "")

    def test_linked_worktree_has_its_own_records(self):
        commit_all(self.repo)
        linked = self.tmp / "linked"
        git(self.repo, "worktree", "add", "-q", "-b", "feature", str(linked))
        self.run_check("c1", "test", "1")
        self.repo = linked
        self.assertEqual(self.report()["proofs"], {})
        self.run_check("c2", "test", "1")
        self.assertEqual(self.report()["proofs"], {"c2": "ran"})

    def test_prune_removes_the_records_of_a_pruned_contract(self):
        remote = self.tmp / "remote.git"
        git(self.tmp, "init", "-q", "--bare", str(remote))
        git(self.repo, "remote", "add", "origin", str(remote))
        self.run_check("c1,c2", "test", "1")
        self.set("demo", "c3", "passed", "looked at it")
        commit_all(self.repo)
        git(self.repo, "push", "-q", "-u", "origin", "main")
        stated = self.repo / ".git" / contract.STATED_DIR / self.path.name
        self.assertTrue(self.records().exists() and stated.exists())
        self.assertEqual(self.here("prune", "--dry-run")[0], 0)
        self.assertTrue(self.records().exists() and stated.exists())
        self.here("prune")
        self.assertFalse(self.path.exists() or self.records().exists())
        self.assertFalse(stated.exists())


class EditTests(Base):
    def setUp(self):
        super().setUp()
        init_repo(self.repo)
        self.write("app.py", "x = 1\n")
        commit_all(self.repo)
        plan = {**PLAN, "decisions": ["CSV with ;", "no BOM"]}
        self.assertEqual(self.plan("new", "demo", plan)[0], 0)
        self.path = next((self.repo / contract.CONTRACTS_DIR).iterdir())
        self.repo_args = ("--repo", str(self.repo))

    def edit(self, *args: str) -> tuple[int, str, str]:
        return self.cli(*self.repo_args, "edit", "demo", *args)

    def criterion(self, criterion_id: str) -> dict:
        criteria = self.read(self.path)["criteria"]
        return next(c for c in criteria if c["id"] == criterion_id)

    def records(self, folder: str) -> dict:
        return contract._load_records(
            contract.find_repo(self.repo), self.path.name, folder
        )

    def test_edit_criterion_text_or_check_opens_it_again(self):
        self.ok(*self.repo_args, "run", "demo", "c1", "--", "test", "1")
        self.set("demo", "c2", "passed", "compared with a sample")
        code, out, _ = self.edit("c1", "--text", "CSV has a header line")
        self.assertEqual(code, 0)
        self.assertIn("c1 is pending again", out)
        self.assertIn("`contract.py run demo c1 -- COMMAND`", out)
        self.assertIn("The review is due again", out)
        self.assertEqual(
            self.criterion("c1"),
            {
                "id": "c1",
                "for": "r1",
                "text": "CSV has a header line",
                "check": "python3 -m unittest",
                "status": "pending",
                "evidence": "",
            },
        )
        self.assertNotIn("c1", self.records(contract.RUNS_DIR))
        self.assertEqual(self.edit("c2", "--check", "diff sample.json out.json")[0], 0)
        c2 = self.criterion("c2")
        self.assertEqual(
            (c2["check"], c2["status"], c2["evidence"]),
            ("diff sample.json out.json", "pending", ""),
        )
        self.assertNotIn("c2", self.records(contract.STATED_DIR))

    def test_edit_criterion_drops_a_decision(self):
        code, out, _ = self.edit("--drop-decision", "1")
        self.assertEqual(code, 0)
        self.assertIn('decision 1 is gone ("CSV with ;")', out)
        self.assertIn("The review is due again", out)
        self.assertEqual(self.read(self.path)["decisions"], ["no BOM"])
        self.assertEqual(self.edit("--drop-decision", "1")[0], 0)
        self.assertNotIn("decisions", self.read(self.path))
        code, _, err = self.edit("--drop-decision", "1")
        self.assertEqual(code, 1)
        self.assertIn("has no decision 1; it has 0", err)

    def test_edit_criterion_refuses_what_contract_py_adds(self):
        before = self.path.read_text()
        automatic = next(
            c["id"]
            for c in self.read(self.path)["criteria"]
            if c["text"].startswith(contract.AUTOMATIC_TEXTS)
        )
        for args, refused in (
            ((automatic, "--text", "x"), "one that contract.py adds itself"),
            ((automatic, "--check", "x"), "one that contract.py adds itself"),
            (("c1", "--text", contract.PROOF_CRITERION), "give your own words"),
            (("c1", "--text", "CSV has a header"), "has this text and check already"),
            (("c9", "--text", "x"), "has no criterion 'c9'"),
        ):
            code, _, err = self.edit(*args)
            with self.subTest(args=args):
                self.assertEqual(code, 1)
                self.assertIn(refused, err)
        self.assertEqual(self.path.read_text(), before)
        for args in (("c1",), ("--drop-decision", "1", "c1"), ()):
            with self.subTest(args=args), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    self.edit(*args)


class ProofTests(Base):
    def setUp(self):
        super().setUp()
        init_repo(self.repo)
        self.write("app.py", "x = 1\n")
        self.write("lib.py", "y = 1\n")
        commit_all(self.repo, "init")
        self.path = self.new("demo", "works", "tested", "third")

    def prove(self, *ids: str) -> None:
        for criterion_id in ids:
            code, out, err = self.here("run", "demo", criterion_id, "--", "test", "1")
            self.assertEqual(code, 0, out + err)

    def said(self, *extra: str) -> list[str]:
        """What the report says: a run before a change is a gap, the rest warnings."""
        report = self.report("demo", *extra)
        return report["gaps"] + report["warnings"]

    def test_ran_or_stated(self):
        self.set("demo", "c2", "passed", "looked at it")
        self.assertEqual(self.report()["proofs"], {})
        self.prove("c1")
        report = self.report()
        self.assertEqual(report["proofs"], {"c1": "ran", "c2": "stated"})
        self.assertIn("| c1 | passed (ran) | works |", report["markdown"])
        self.assertIn("| c2 | passed (stated) | tested |", report["markdown"])
        self.assertIn("| c3 | pending | third |", report["markdown"])
        self.set("demo", "c1", "passed", "looked at it")
        self.assertEqual(self.report()["proofs"]["c1"], "stated")

    def test_a_failed_run_called_passed_is_only_stated(self):
        self.here("run", "demo", "c1", "--", "false")
        data = self.read(self.path)
        data["criteria"][0]["status"] = "passed"
        self.path.write_text(json.dumps(data), encoding="utf-8")
        self.assertEqual(self.report()["proofs"], {"c1": "stated"})

    def test_changed_files_outdate_the_runs_before(self):
        self.prove("c1", "c2", "c3")
        self.assertTrue(self.report()["ok"])
        self.write("app.py", "x = 2\n")
        report = self.report()
        self.assertFalse(report["ok"])
        self.assertEqual(
            report["gaps"],
            [
                "c1, c2, c3 were proven before these files changed: app.py; "
                "repeat the check with `contract.py run demo --again`"
            ],
        )
        self.assertEqual(report["warnings"], [])
        self.here("run", "demo", "c2,c3", "--", "test", "again")
        (gap,) = self.said()
        self.assertIn("c1 was proven before these files changed: app.py;", gap)
        self.assertEqual(self.here("run", "demo", "--again")[0], 0)
        self.assertEqual(self.said(), [])
        # Back to the tested content is no change.
        self.write("app.py", "x = 3\n")
        self.write("app.py", "x = 2\n")
        self.assertEqual(self.said(), [])

    def test_outdated_run_gap_until_the_check_ran_again(self):
        self.prove("c1")
        self.set("demo", "c2,c3", "passed", "looked at it")
        self.write("app.py", "x = 2\n")
        gap = (
            "c1 was proven before these files changed: app.py; repeat the check with "
            "`contract.py run demo --again`"
        )
        report = self.report()
        self.assertEqual((report["ok"], report["gaps"]), (False, [gap]))
        (group,) = report["outdated"]
        self.assertEqual((group["criteria"], group["files"]), (["c1"], ["app.py"]))
        self.assertIsInstance(group["seconds"], float)
        git(self.repo, "add", "-A")
        self.assertEqual(self.report("demo", "--staged")["gaps"], [gap])
        # A record of an older version has no duration, and still counts.
        records = self.repo / ".git" / contract.RUNS_DIR / self.path.name
        data = json.loads(records.read_text())
        del data["c1"]["seconds"]
        records.write_text(json.dumps(data))
        report = self.report()
        self.assertEqual(
            (report["gaps"], report["outdated"][0]["seconds"]), ([gap], None)
        )
        self.assertEqual(self.here("run", "demo", "--again")[0], 0)
        self.assertEqual(self.report()["outdated"], [])
        # Only documentation stays a warning.
        self.write("README.md", "Text\n")
        report = self.report()
        self.assertEqual((report["ok"], report["outdated"]), (True, []))
        self.assertIn("only documentation changed", " ".join(report["warnings"]))

    def test_outdated_run_gap_is_pinned_at_the_commit_of_the_contract(self):
        self.prove("c1")
        self.set("demo", "c2,c3", "passed", "looked at it")
        commit_all(self.repo)
        self.write("lib.py", "y = 2\n")
        commit_all(self.repo)
        self.write("app.py", "x = 2\n")
        for extra in ((), ("--staged",)):
            report = self.report("demo", *extra)
            self.assertEqual((report["ok"], report.get("outdated")), (True, []))
        # A task that goes on changes its contract, so what it changed counts again,
        # also after its next commit.
        self.write("lib.py", "y = 3\n")
        self.here("run", "demo", "c2", "--", "test", "2")
        changed = "c1 was proven before these files changed: app.py, lib.py; repeat"
        for commit in (False, True):
            if commit:
                commit_all(self.repo)
            (gap,) = self.report()["gaps"]
            self.assertTrue(gap.startswith(changed), gap)

    def test_the_plan_file_is_no_changed_file(self):
        plan = self.write("plan.json", json.dumps(PLAN))
        self.assertEqual(self.here("new", "planned", "--from", str(plan))[0], 0)
        self.here("run", "planned", "c1", "--", "test", "1")
        self.set("planned", "c2,c3", "passed", "looked at it")
        git(self.repo, "add", contract.CONTRACTS_DIR)
        self.assertEqual(self.report("planned", "--staged")["warnings"], [])
        for change in (lambda: plan.write_text("{}"), plan.unlink):
            change()
            self.assertEqual(self.report("planned")["warnings"], [])
            self.assertEqual(self.report("planned", "--staged")["warnings"], [])
            out = self.here("run", "planned", "--again")[1]
            self.assertEqual(out, "Nothing to repeat.\n")
        self.write("app.py", "x = 2\n")
        self.assertIn("files changed: app.py;", self.report("planned")["warnings"][0])

    def test_documentation_repeats_only_the_checks_that_read_it(self):
        self.write("README.md", "a\n")
        self.prove("c1")
        self.here("run", "demo", "c2", "--", "grep", "-q", ".", "./README.md")
        self.prove("c3")
        self.write("README.md", "b\n")
        self.write("ENVIRONMENT.md", "new\n")
        self.assertEqual(
            self.said(),
            [
                "c2 was proven before these files changed: ENVIRONMENT.md, "
                "README.md; repeat the check with `contract.py run demo --again`",
                "warning: only documentation changed after the check of c1, c3: "
                "ENVIRONMENT.md, README.md; repeat it only if it reads these files, "
                "with `contract.py run demo c1,c3 -- COMMAND`",
            ],
        )
        code, out, _ = self.here("run", "demo", "--again")
        self.assertEqual((code, out.count("passed:")), (0, 1))
        self.assertIn("c2 passed", out)
        # Rules for agents are what an agent project tests, so they count as code.
        self.write("AGENTS.md", "rule\n")
        self.assertIn("c1, c3 were proven before", " ".join(self.said()))

    def test_every_run_renews_the_contract(self):
        self.prove("c1")
        before = self.path.read_text()
        later = FIXED_NOW + timedelta(seconds=1)
        self.here("run", "demo", "c1", "--", "test", "1", now=later)
        self.assertNotEqual(self.path.read_text(), before)

    def test_every_kind_of_change_is_named(self):
        self.write("gone.txt", "")
        self.write("old name", "")
        (self.repo / "link").symlink_to("app.py")
        self.prove("c1")
        (self.repo / "gone.txt").unlink()
        (self.repo / "old name").rename(self.repo / "new\nname")
        (self.repo / "lib.py").unlink()
        (self.repo / "link").unlink()
        (self.repo / "link").symlink_to("other")
        (warning,) = self.said()
        self.assertIn(": gone.txt, lib.py, link, new name, old name;", warning)
        self.write("z1", "")
        self.write("z2", "")
        self.assertIn("old name and 2 more;", self.said()[0])

    def test_a_carriage_return_in_a_name(self):
        name = "cr\rname"
        self.write(name, "1")
        self.prove("c1")
        self.assertEqual(self.said(), [])
        self.write(name, "2")
        self.assertIn("files changed: cr name;", self.said()[0])

    def test_staged_rename(self):
        git(self.repo, "mv", "app.py", "renamed.py")
        self.prove("c1")
        git(self.repo, "add", contract.CONTRACTS_DIR)
        for extra in ((), ("--staged",)):
            with self.subTest(extra=extra):
                self.assertEqual(self.said(*extra), [])
        self.write("app.py", "x = 1\n")
        self.assertIn("files changed: app.py;", self.said()[0])

    def test_files_links_and_folders_that_replace_each_other(self):
        self.write("util", "a file")
        self.write("other/x", "the other")
        self.write("docs/x", "a folder")
        (self.repo / "link").symlink_to("other")
        commit_all(self.repo)
        (self.repo / "util").unlink()
        self.write("util/mod.py", "")
        (self.repo / "link").unlink()
        self.write("link/y", "")
        shutil.rmtree(self.repo / "docs")
        (self.repo / "docs").symlink_to("other")
        self.prove("c1")
        self.assertEqual(self.said(), [])
        git(self.repo, "add", "-A")
        self.assertEqual(self.said("--staged"), [])
        commit_work(self.repo)
        self.assertEqual(self.said(), [])
        self.write("util/mod.py", "1")
        self.assertIn("files changed: util/mod.py;", self.said()[0])

    def test_unmerged_files(self):
        git(self.repo, "checkout", "-qb", "other")
        self.write("app.py", "x = 2\n")
        git(self.repo, "commit", "-qam", "theirs")
        git(self.repo, "checkout", "-q", "main")
        self.write("app.py", "x = 3\n")
        git(self.repo, "commit", "-qam", "ours")
        with self.assertRaises(AssertionError):
            git(self.repo, "merge", "-q", "other")
        self.prove("c1")
        self.assertEqual(self.said(), [])
        self.write("app.py", "x = 4\n")
        self.assertIn("files changed: app.py;", self.said()[0])
        git(self.repo, "add", contract.CONTRACTS_DIR)
        self.assertIn("files changed: app.py;", self.said("--staged")[0])

    def test_unreadable_file_does_not_hide_other_changes(self):
        self.write("private", "").chmod(0)
        self.prove("c1")
        self.assertEqual(self.said(), [])
        self.write("app.py", "x = 2\n")
        self.assertIn("files changed: app.py;", self.said()[0])

    def test_a_link_counts_by_its_target_not_by_the_content_there(self):
        self.write("same.py", "x = 1\n")
        link = self.repo / "link"
        link.symlink_to("app.py")
        self.prove("c1")
        commit_work(self.repo)
        self.assertEqual(self.said(), [])
        link.unlink()
        link.symlink_to("same.py")
        self.assertIn("files changed: link;", self.said()[0])

    def test_unusual_names_and_content(self):
        for name in ('"quoted"', "back\\slash", "ä b", "tab\tname"):
            self.write(name, "1")
        try:
            (self.repo / os.fsdecode(b"bad\xff")).write_text("1")
        except OSError:  # a file system that only takes UTF-8 names
            self.write("bad", "1")
        os.mkfifo(self.repo / "fifo")
        self.write(".gitattributes", "*.txt text eol=lf\n")
        (self.repo / "crlf.txt").write_bytes(b"a\r\nb\r\n")
        self.prove("c1")
        self.assertEqual(self.said(), [])
        # Staging stores a converted copy; the file did not change.
        git(self.repo, "add", "-A", "--", ":!fifo")
        self.assertEqual(self.said(), [])
        git(self.repo, "add", contract.CONTRACTS_DIR)
        self.assertEqual(self.said("--staged"), [])
        for path in self.repo.glob("ba*"):
            path.write_text("2")
        code, out, err = self.here("report", "demo")
        self.assertEqual(code, 1)
        self.assertIn("back\\slash, bad", out)

    def test_a_commit_of_the_tested_files_is_no_change(self):
        self.write("app.py", "x = 2\n")
        self.write("new.py", "")
        git(self.repo, "rm", "-q", "lib.py")
        self.prove("c1")
        commit_work(self.repo)
        self.assertEqual(self.said(), [])
        self.write("lib.py", "y = 2\n")
        commit_work(self.repo)
        self.assertIn("files changed: lib.py;", self.said()[0])

    def test_unborn_branch(self):
        self.repo = init_repo(self.tmp / "fresh")
        self.write("a.py", "")
        self.new("demo", "works")
        self.prove("c1")
        self.assertEqual(self.said(), [])
        commit_work(self.repo)
        self.assertEqual(self.said(), [])
        self.write("a.py", "1")
        self.assertIn("files changed: a.py;", self.said()[0])

    def test_submodule_counts_by_its_commit(self):
        inner = init_repo(self.repo / "inner")
        (inner / "f").write_text("1")
        commit_all(inner)
        self.prove("c1")
        self.assertEqual(self.said(), [])
        (inner / "f").write_text("2")
        commit_all(inner)
        self.assertIn("files changed: inner;", self.said()[0])

    def test_checks_that_write_the_same_file_do_not_outdate_each_other(self):
        writes = ("sh", "-c", "date +%N > results.xml; touch results.xml")
        self.write("results.xml", "from an earlier test run")
        for criterion_id in ("c1", "c2"):
            self.here("run", "demo", criterion_id, "--", *writes)
        self.assertEqual(self.said(), [])
        self.assertEqual(self.here("run", "demo", "--again")[1], "Nothing to repeat.\n")
        self.write("results.xml", "by hand")
        self.assertIn("files changed: results.xml;", self.said()[0])
        self.here("run", "demo", "--again")
        self.assertEqual(self.said(), [])
        (self.repo / "results.xml").unlink()
        self.assertEqual(self.said(), [])
        self.write("app.py", "x = 2\n")
        self.assertIn("files changed: app.py;", self.said()[0])

    def test_a_new_file_that_a_check_formatted_is_proven_after_the_repeat(self):
        self.write("new.py", "y=1")
        self.prove("c1")
        self.here("run", "demo", "c2", "--", "sh", "-c", "echo 'y = 1' > new.py")
        # Like a tracked file: nobody can tell this from an edit during the run.
        self.assertIn("c1, c2 were proven before these files changed", self.said()[0])
        self.here("run", "demo", "--again")
        self.assertEqual(self.said(), [])
        git(self.repo, "add", "-A")
        for extra in ((), ("--staged",)):
            with self.subTest(extra=extra):
                self.assertEqual(self.said(*extra), [])
        self.write("new.py", "y = 2\n")
        self.assertIn("c1, c2 were proven before", self.said()[0])

    def test_lost_commit_is_reported(self):
        self.prove("c1")
        records = self.repo / ".git" / contract.RUNS_DIR / self.path.name
        data = json.loads(records.read_text())
        data["c1"]["head"] = "1" * 40
        records.write_text(json.dumps(data))
        self.write("app.py", "x = 2\n")
        git(self.repo, "add", "-A")
        for extra in ((), ("--staged",)):
            with self.subTest(extra=extra):
                self.assertIn("the tested commit is gone", self.said(*extra)[0])
        self.assertEqual(self.here("run", "demo", "--again")[0], 0)
        self.assertEqual(self.said(), [])

    def test_staged_compares_only_the_staged_change(self):
        self.write("app.py", "x = 2\n")
        self.prove("c1")
        git(self.repo, "add", "-A")
        self.assertEqual(self.said("--staged"), [])
        # A later change that is not staged does not concern this commit.
        self.write("lib.py", "y = 2\n")
        self.assertEqual(self.said("--staged"), [])
        self.assertIn("lib.py", self.said()[0])
        git(self.repo, "add", "lib.py")
        (warning,) = self.said("--staged")
        self.assertIn("c1 was proven before these files changed: lib.py;", warning)

    def test_staged_names_files_that_the_checks_saw_but_the_commit_lacks(self):
        self.write("app.py", "x = 2\n")
        self.write("new.py", "")
        self.write("__pycache__/app.cpython-314.pyc", "")
        self.prove("c1", "c2")
        git(self.repo, "add", "app.py", contract.CONTRACTS_DIR)
        expected = [
            "warning: the checks also saw unstaged files: new.py; stage them if "
            "the commit needs them"
        ]
        self.assertEqual(self.said("--staged"), expected)
        (self.repo / "new.py").unlink()
        self.assertEqual(self.said("--staged"), expected)

    def test_staged_ignores_files_that_other_commits_changed(self):
        self.write("lib.py", "y = 2\n")
        self.prove("c1")
        git(self.repo, "add", "lib.py")
        git(self.repo, "commit", "-qm", "tested")
        self.write("lib.py", "y = 3\n")
        git(self.repo, "rm", "-q", "app.py")
        git(self.repo, "add", "lib.py")
        git(self.repo, "commit", "-qm", "changed since")
        git(self.repo, "add", contract.CONTRACTS_DIR)
        self.assertEqual(self.said("--staged"), [])

    def test_partly_staged_file_is_not_what_was_tested(self):
        def partly() -> list[str]:
            self.write("app.py", "x = 2\n")
            git(self.repo, "add", "-A")
            self.write("app.py", "x = 3\n")
            self.prove("c1")
            git(self.repo, "add", contract.CONTRACTS_DIR)
            return self.said("--staged")

        (warning,) = partly()
        self.assertIn("c1 saw app.py with changes that are not staged;", warning)
        self.assertNotIn("--again", warning)
        # Both ways that the warning names.
        git(self.repo, "add", "app.py")
        self.assertEqual(self.said("--staged"), [])
        self.assertEqual(len(partly()), 1)
        copy = self.tmp / "copy"
        git(self.repo, "checkout-index", "-a", f"--prefix={copy}/")
        self.assertEqual((copy / "app.py").read_text(), "x = 2\n")
        self.set("demo", "c1", "passed", "passed in a copy of the staged files")
        git(self.repo, "add", contract.CONTRACTS_DIR)
        self.assertEqual(self.said("--staged"), [])
        # Changed again after the check: repeating it is the right advice.
        self.prove("c1")
        self.write("app.py", "x = 4\n")
        git(self.repo, "add", contract.CONTRACTS_DIR)
        (warning,) = self.said("--staged")
        self.assertIn("files changed: app.py; repeat the check with", warning)

    def test_reading_writes_neither_index_nor_objects(self):
        self.write("app.py", "x = 2\n")
        self.prove("c1")
        git(self.repo, "add", contract.CONTRACTS_DIR)
        self.write("new.py", "never stored")
        os.utime(self.repo / "lib.py", (1577836800, 1577836800))

        def snapshot():
            return {
                str(path): (
                    path.stat().st_mtime_ns,
                    path.is_file() and path.read_bytes(),
                )
                for path in (self.repo / ".git").rglob("*")
            }

        before = snapshot()
        self.assertEqual(self.report()["proofs"], {"c1": "ran"})
        self.report("demo", "--staged")
        self.assertEqual(snapshot(), before)

    def test_number_of_git_calls_does_not_grow(self):
        def calls() -> int:
            with mock.patch.object(contract, "_git", wraps=contract._git) as spy:
                self.report()
            return spy.call_count

        self.write("app.py", "x = 2\n")
        (self.repo / "link").symlink_to("app.py")
        self.prove("c1", "c2", "c3")
        few = calls()
        for number in range(30):
            self.write(f"more/{number}.py", str(number))
            (self.repo / f"more/link{number}").symlink_to(f"{number}.py")
        self.prove("c1")  # the same command, so for all three
        # The tree of a commit is kept, so a later report reads fewer Git states.
        self.assertLessEqual(calls(), few)


class StatedTests(Base):
    """Evidence that `set` takes, when files change afterwards."""

    def setUp(self):
        super().setUp()
        init_repo(self.repo)
        self.write("app.py", "x = 1\n")
        self.write("lib.py", "y = 1\n")
        commit_all(self.repo, "init")
        self.path = self.new("demo", "works", "tested", "third")

    def warnings(self, *extra: str) -> list[str]:
        return self.report("demo", *extra)["warnings"]

    def test_changed_code_warns_without_changing_the_result(self):
        self.set("demo", "c1,c2", "passed", "looked at it")
        self.set("demo", "c3", "n/a", "no user interface")
        before = self.report()
        self.assertEqual((before["ok"], before["warnings"]), (True, []))
        # The rule is that of `run`: documentation and contracts do not count.
        self.write("README.md", "new\n")
        self.new("other", "x")
        self.assertEqual(self.warnings(), [])
        self.write("app.py", "x = 2\n")
        self.write("lib.py", "y = 2\n")
        report = self.report()
        self.assertEqual(
            report.pop("warnings"),
            [
                "warning: c1, c2 were stated before these files changed: app.py, "
                "lib.py; does it still hold? Then repeat `set`, or say in the final "
                "answer that it was seen on an earlier version"
            ],
        )
        before.pop("warnings")
        self.assertEqual(report, before)
        code, out, err = self.here("report", "demo", "--short")
        self.assertEqual(code, 0)
        self.assertIn(
            "- c1 stated on an earlier version, not run: works (looked at it)\n", out
        )
        self.assertIn("c1, c2 were stated before", err)
        # next_step.py finds what `--again` repeats by these words.
        self.assertNotIn("proven before", err)
        self.write("app.py", "x = 1\n")
        self.write("lib.py", "y = 1\n")
        self.assertEqual(self.warnings(), [])

    def test_new_evidence_replaces_it(self):
        def outdated() -> None:
            self.set("demo", "c1", "passed", "looked at it")
            self.write("app.py", f"x = {time.monotonic_ns()}\n")
            self.assertIn("c1 was stated before", "".join(self.warnings()))

        outdated()
        self.set("demo", "c1", "passed", "looked at it")
        self.assertEqual(self.warnings(), [])
        outdated()
        self.assertEqual(self.here("run", "demo", "c1", "--", "test", "1")[0], 0)
        self.assertEqual(self.warnings(), [])
        outdated()
        self.set("demo", "c1", "failed", "looked at it")
        self.assertEqual(self.warnings(), [])
        outdated()
        text = self.path.read_text().replace("looked at it", "edited by hand")
        self.path.write_text(text)
        self.assertEqual(self.warnings(), [])

    def test_it_is_no_run(self):
        self.set("demo", "c1", "passed", "looked at it")
        self.write("app.py", "x = 2\n")
        self.assertEqual(self.report()["proofs"], {})
        repo = contract.find_repo(self.repo)
        self.assertEqual(contract.load_runs(repo, self.path.name), {})
        self.assertEqual(self.here("run", "demo", "--again")[1], "Nothing to repeat.\n")
        # What a check writes is no change of the code either.
        self.set("demo", "c1", "passed", "looked at it")
        self.here("run", "demo", "c2", "--", "sh", "-c", "date > results.xml")
        report = self.report()
        self.assertEqual(report["proofs"], {"c1": "stated", "c2": "ran"})
        self.assertEqual(report["warnings"], [])
        # The evidence of a run, entered again by hand, is still that of the run.
        self.set("demo", "c2", "passed", report["criteria"][1]["evidence"])
        self.write("app.py", "x = 3\n")
        (proven,), (stated,) = self.report()["gaps"], self.warnings()
        self.assertIn("c2 was proven before these files changed: app.py;", proven)
        self.assertIn("c1 was stated before these files changed: app.py;", stated)

    def test_staged_looks_only_at_the_staged_files(self):
        self.write("app.py", "x = 2\n")
        self.set("demo", "c1", "passed", "looked at it")
        git(self.repo, "add", "-A")
        self.write("lib.py", "y = 2\n")
        self.assertEqual(self.warnings("--staged"), [])
        self.assertIn("files changed: lib.py;", self.warnings()[0])
        git(self.repo, "add", "lib.py")
        (warning,) = self.warnings("--staged")
        self.assertIn("c1 was stated before these files changed: lib.py;", warning)
        out = self.here("report", "demo", "--staged", "--short")[1]
        self.assertIn("- c1 stated on an earlier version, not run: works", out)

    def test_set_works_when_the_files_cannot_be_read(self):
        self.write("app.py", "x = 2\n")
        index = self.repo / ".git" / "index"
        content = index.read_bytes()
        index.write_bytes(b"damaged")
        code, _, err = self.here("set", "demo", "c1", "passed", "--evidence", "ok")
        self.assertEqual(code, 0)
        self.assertIn("later changes to the tested files will not be noticed", err)
        index.write_bytes(content)
        self.assertEqual(self.read(self.path)["criteria"][0]["status"], "passed")
        self.assertEqual(self.warnings(), [])
        (self.repo / ".git" / contract.STATED_DIR).write_text("in the way")
        code, _, err = self.here("set", "demo", "c1", "passed", "--evidence", "ok")
        self.assertEqual(code, 0)
        self.assertIn("will not be noticed", err)

    def test_without_a_commit_or_without_git(self):
        self.repo = init_repo(self.tmp / "fresh")
        self.write("a.py", "")
        self.new("demo", "works")
        self.set("demo", "c1", "passed")
        self.assertEqual(self.warnings(), [])
        self.write("a.py", "1")
        self.assertIn(
            "c1 was stated before these files changed: a.py;", *self.warnings()
        )
        self.repo = self.tmp / "plain"
        self.repo.mkdir()
        self.new("demo", "works")
        code, _, err = self.here("set", "demo", "c1", "passed", "--evidence", "ok")
        self.assertEqual((code, err), (0, ""))
        self.write("a.py", "")
        self.assertEqual(self.warnings(), [])


class LockTests(Base):
    def setUp(self):
        super().setUp()
        init_repo(self.repo)

    def start(self, *args: str) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [sys.executable, "-B", str(SCRIPT), "--repo", str(self.repo), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def finish(self, *processes: subprocess.Popen[str]) -> list[int]:
        for process in processes:
            process.communicate(timeout=60)
        return [process.returncode for process in processes]

    def test_writers_wait_for_each_other(self):
        path = self.new("demo", "a", "b", "c")
        commands = (
            ("set", "demo", "c1", "passed", "--evidence", "ok"),
            ("add", "demo", "--criterion", "d"),
            ("run", "demo", "c2", "--", "test", "1"),
            ("new", "other", "--title", "T", "--criterion", "x"),
            ("prune",),
        )
        folder = os.open(path.parent, os.O_RDONLY)
        try:
            fcntl.flock(folder, fcntl.LOCK_EX)
            processes = [self.start(*command) for command in commands]
            time.sleep(1)
            self.assertEqual([p.poll() for p in processes], [None] * len(processes))
            data = self.read(path)
            self.assertEqual(len(data["criteria"]), 3)
            data["title"] = "Changed meanwhile"
            path.write_text(json.dumps(data), encoding="utf-8")
        finally:
            os.close(folder)
        self.assertEqual(self.finish(*processes), [0] * len(processes))
        data = self.read(path)
        self.assertEqual(data["title"], "Changed meanwhile")
        self.assertEqual(
            [c["status"] for c in data["criteria"]],
            ["passed", "passed", "pending", "pending"],
        )
        names = sorted(p.name[11:] for p in path.parent.iterdir())
        self.assertEqual(names, ["demo.json", "other.json"])

    def test_parallel_updates_lose_nothing(self):
        path = self.new("demo", *(f"part {n}" for n in range(8)))
        processes = [
            self.start("run", "demo", f"c{n}", "--", "test", str(n))
            for n in range(1, 7)
        ]
        processes += [self.start("add", "demo", "--criterion", f"x{n}") for n in "abc"]
        self.assertEqual(self.finish(*processes), [0] * 9)
        data = self.read(path)
        self.assertEqual(len({c["id"] for c in data["criteria"]}), 11)
        self.assertEqual(self.report()["proofs"], {f"c{n}": "ran" for n in range(1, 7)})

    def test_a_running_command_does_not_hold_the_lock(self):
        self.new("demo", "a", "b")
        go = self.tmp / "go"
        waiting = self.start(
            "run",
            "demo",
            "c1",
            "--",
            "sh",
            "-c",
            f"until [ -e {shlex.quote(str(go))} ]; do sleep 0.05; done",
        )
        try:
            other = self.start("set", "demo", "c2", "passed", "--evidence", "ok")
            self.assertEqual(self.finish(other), [0])
            self.assertIsNone(waiting.poll())
        finally:
            go.touch()
        self.assertEqual(self.finish(waiting), [0])
        self.assertEqual(self.report()["open"], [])


if __name__ == "__main__":
    unittest.main()
