#!/usr/bin/env python3
"""Tests for supply_chain.py. Fake scanners stand in for the real ones."""

import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import supply_chain  # noqa: E402

# Each fake answers from a JSON file, and finds what the check plants on purpose.
FAKE = r"""#!{python}
import json, os, sys
from pathlib import Path
name, args = Path(sys.argv[0]).name, sys.argv[1:]
version = {versions}[name]
if args in (["version"], ["--version"]):
    print("version", version)
    sys.exit()
plan = json.loads(Path({plan!r}).read_text())
with open({log!r}, "a") as log:
    log.write(json.dumps([name, args, sorted(os.environ)]) + "\n")
if name == "betterleaks":
    planted = Path(args[1]).name == "planted"
    found = plan["planted_leaks"] if planted else plan["leaks"]
    report = {{"scan": {{"state": plan["scan_state"]}}, "findings": found}}
    Path(args[args.index("--output") + 1]).write_text(json.dumps(report))
    sys.exit(1 if found else 0)
if name == "syft":
    parts = []
    for purl, file in plan["parts"] if args[1].startswith("dir:") else []:
        version = purl.rsplit("@", 1)[1] if "@" in purl else "UNKNOWN"
        place = {{"name": "syft:location:0:path", "value": "/" + file}}
        parts.append(
            {{
                "type": "library",
                "purl": purl,
                "version": version,
                "properties": [place],
            }}
        )
    output = args[args.index("--output") + 1].split("=", 1)[1]
    bom = {{"bomFormat": "CycloneDX", "source": args[1], "components": parts}}
    Path(output).write_text(json.dumps(bom))
    sys.exit()
if plan["osv_exit"]:
    print("could not load db", file=sys.stderr)
    sys.exit(plan["osv_exit"])
results = []
for path in [args[i + 1] for i, a in enumerate(args) if a == "--lockfile"]:
    packages = []
    for part in json.loads(Path(path).read_text())["components"]:
        groups = plan["groups"].get(part["purl"], [])
        if "planted" in path and plan["finds_planted"]:
            groups = [{{"ids": ["X-1"], "max_severity": "9.0"}}]
        if groups:
            info = {{"name": part["name"], "version": part["version"], "ecosystem": "E"}}
            fixed = {{"package": info, "ranges": [{{"events": [{{"fixed": "9.9"}}]}}]}}
            known = [{{"id": g["ids"][0], "affected": [fixed]}} for g in groups]
            packages.append(
                {{"package": info, "groups": groups, "vulnerabilities": known}}
            )
    results.append({{"source": {{"path": path}}, "packages": packages}})
print(json.dumps({{"results": results}}))
sys.exit(1)
"""


ALPHA = ["pkg:pypi/alpha@1.0", "requirements.txt"]


def git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    return subprocess.run(
        ["git", *who, *args],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="supply-chain-test-")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / "app"
        self.repo.mkdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.repo)

    def write(self, name, text=""):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def run_check(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = supply_chain.main(list(args))
        return code, out.getvalue()


class CheckTests(Base):
    def setUp(self):
        super().setUp()
        git(self.repo, "init", "-q", "-b", "main")
        self.write("requirements.txt", "alpha==1.0\n")
        self.commit()
        tools = self.base / "bin"
        tools.mkdir()
        self.plan_file, self.log = self.base / "plan.json", self.base / "log"
        versions = {name: tool.version for name, tool in supply_chain.TOOLS.items()}
        for name in versions:
            text = FAKE.format(
                python=sys.executable,
                versions=versions,
                plan=str(self.plan_file),
                log=str(self.log),
            )
            (tools / name).write_text(text)
            (tools / name).chmod(0o755)
        self.plan()
        changes = {
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
            "XDG_CACHE_HOME": str(self.base / "cache"),
            "SYFT_EXCLUDE": "x",
            "GIT_DIR": "/nonexistent",
        }
        patch = mock.patch.dict(os.environ, changes)
        patch.start()
        self.addCleanup(patch.stop)

    def commit(self):
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "work")

    def plan(self, **changes):
        plan = {
            "planted_leaks": [{"rule_id": "planted"}],
            "leaks": [],
            "scan_state": "complete",
            "parts": [ALPHA],
            "groups": {},
            "osv_exit": 0,
            "finds_planted": True,
        }
        self.plan_file.write_text(json.dumps(plan | changes))

    def calls(self, name):
        rows = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [(args, env) for tool, args, env in rows if tool == name]

    def test_a_clean_commit_passes_and_the_sbom_is_written(self):
        sbom = self.base / "sbom.cdx.json"
        code, out = self.run_check("--sbom", str(sbom))
        self.assertEqual(code, 0, out)
        self.assertIn("Secrets: 0 found in 1 commits", out)
        self.assertIn("SBOM of the commit: 1 pypi", out)
        self.assertIn(f"OK: commit {self.head()}", out)
        self.assertEqual(json.loads(sbom.read_text())["bomFormat"], "CycloneDX")
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")
        # The project's names stay here, and outside settings change nothing.
        ((args, env),) = self.calls("osv-scanner")
        self.assertIn("--offline-vulnerabilities", args)
        self.assertNotIn("SYFT_EXCLUDE", env)
        self.assertNotIn("GIT_DIR", env)

    def head(self):
        return git(self.repo, "rev-parse", "HEAD")

    def test_secrets_fail_without_showing_them(self):
        leak = {
            "rule_id": "github-pat",
            "match": {"value": "SECRET", "fingerprint": "f00"},
            "attributes": {"git.sha": "a" * 40},
            "location": {"path": "a.py", "start_line": 3},
        }
        self.plan(leaks=[leak])
        code, out = self.run_check()
        self.assertEqual(code, 1)
        expected = "github-pat in a.py:3, commit aaaaaaaaaaaa, fingerprint f00"
        self.assertIn(expected, out)
        self.assertNotIn("SECRET", out)
        self.assertTrue(
            all("--redact" in args for args, _ in self.calls("betterleaks"))
        )

    def test_before_a_push_only_new_commits_are_searched(self):
        def commit(name):
            self.write(name, name)
            self.commit()
            return git(self.repo, "rev-parse", "HEAD").strip()

        old = commit("old")
        # The remote does not exist yet, so everything is new to it.
        code, out = self.run_check("--outgoing", "origin")
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"^Secrets: 0 found in [1-9]\d* commits\n")
        self.assertIn("the remote did not answer", out)
        self.assertEqual(self.calls("syft"), [])
        git(self.repo, "update-ref", "refs/remotes/origin/main", old)
        self.assertIn("in 0 commits", self.run_check("--outgoing", "origin")[1])
        git(self.repo, "checkout", "-q", "-b", "feature")
        first = commit("first")
        git(self.repo, "checkout", "-q", "main")
        other = commit("from-others")
        git(self.repo, "update-ref", "refs/remotes/origin/main", other)
        git(self.repo, "checkout", "-q", "feature")
        merge = ("merge", "-q", "--no-edit", "main")
        git(
            self.repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", *merge
        )
        for sha, code in ((other, 0), (old, 0), (first, 1)):
            with self.subTest(sha=sha):
                leak = {"rule_id": "x", "attributes": {"git.sha": sha}}
                self.plan(leaks=[leak])
                result, out = self.run_check("--outgoing", "origin")
                self.assertEqual(result, code, out)
                self.assertIn(f"Secrets: {code} found in 2 commits", out)
                self.assertEqual("Do not push these commits" in out, bool(code))
        # A merge repeats what it took over; that alone is nothing new.
        head = git(self.repo, "rev-parse", "HEAD").strip()
        for path, line, code in (("from-others", 1, 0), ("first", 1, 0), ("no", 1, 1)):
            with self.subTest(path=path):
                place = {"path": path, "start_line": line, "end_line": line}
                leak = {"rule_id": "x", "attributes": {"git.sha": head}}
                self.plan(leaks=[leak | {"location": place}])
                result, out = self.run_check("--outgoing", "origin")
                self.assertEqual(result, code, out)
        # Another remote may have none of it.
        self.plan(leaks=[{"rule_id": "x", "attributes": {"git.sha": old}}])
        self.assertEqual(self.run_check("--outgoing", "public")[0], 1)

    def remote(self, name):
        git(self.base, "init", "-q", "--bare", "-b", "main", name)
        return str(self.base / name)

    def outgoing(self, where, *leaks):
        """The exit code and the number of new commits, with leaks in these commits."""
        found = [{"rule_id": "x", "attributes": {"git.sha": sha}} for sha in leaks]
        self.plan(leaks=found)
        code, out = self.run_check("--outgoing", where)
        self.assertNotIn("remote", out)
        return code, int(out.partition(" found in ")[2].split()[0])

    def test_a_secret_that_left_the_remote_is_not_pushed_again(self):
        good = self.head().strip()
        self.write("leak", "1")
        self.commit()
        leak = self.head().strip()
        url = self.remote("shared.git")
        git(self.repo, "remote", "add", "origin", url)
        git(self.repo, "push", "-q", "-u", "origin", "main")
        self.write("work", "1")
        self.commit()
        self.assertEqual(self.outgoing("origin", leak), (0, 1))
        # On another computer the secret is taken out and other work goes on.
        git(self.base, "clone", "-q", url, "other")
        git(self.base / "other", "reset", "-q", "--hard", good)
        (self.base / "other/clean").write_text("1", encoding="utf-8")
        git(self.base / "other", "add", "-A")
        git(self.base / "other", "commit", "-q", "-m", "clean")
        git(self.base / "other", "push", "-q", "--force", "origin", "main")
        git(self.base / "other", "push", "-q", "origin", "HEAD:refs/tags/new")
        # With this setting, Git gets all tags of a remote that is given by address.
        git(self.repo, "config", "fetch.pruneTags", "true")
        names = git(self.repo, "for-each-ref")
        for where in (url, "origin"):
            with self.subTest(where=where):
                self.assertEqual(self.outgoing(where, leak), (1, 2))
                self.assertEqual(git(self.repo, "for-each-ref"), names)
        self.assertFalse((self.repo / ".git/FETCH_HEAD").exists())

    def test_a_partial_clone_downloads_nothing_for_the_question(self):
        url = self.remote("large.git")
        git(self.base / "large.git", "config", "uploadpack.allowFilter", "true")
        git(self.repo, "push", "-q", url, "main")
        partial = ("clone", "-q", "--filter=blob:none", f"file://{url}", "partial")
        git(self.base, *partial)
        self.write("theirs", "1")
        self.commit()
        git(self.repo, "push", "-q", url, "main:refs/heads/theirs")
        before = git(self.base / "partial", "count-objects", "-v")
        os.chdir(self.base / "partial")
        self.assertEqual(self.outgoing("origin"), (0, 0))
        self.assertEqual(git(self.base / "partial", "count-objects", "-v"), before)

    def test_the_remote_itself_says_what_it_has(self):
        remote, outgoing = self.remote, self.outgoing
        old = self.head().strip()
        first, fork, empty = remote("first.git"), remote("fork.git"), remote("empty")
        for url in (first, fork):
            git(self.repo, "push", "-q", url, "main")
        self.write("work", "1")
        self.commit()
        new = self.head().strip()
        git(self.repo, "remote", "add", "origin", first)
        git(self.repo, "remote", "add", "fork", fork)
        # Neither was ever fetched, and an address has no fetched branches at all.
        for where in ("origin", "fork", fork):
            with self.subTest(where=where):
                self.assertEqual(outgoing(where, old), (0, 1))
                self.assertEqual(outgoing(where, new), (1, 1))
        # Somebody else pushed: what was fetched before still counts.
        git(self.repo, "fetch", "-q", "origin")
        git(self.base, "clone", "-q", first, "other")
        (self.base / "other/theirs").write_text("1", encoding="utf-8")
        git(self.base / "other", "add", "-A")
        git(self.base / "other", "commit", "-q", "-m", "theirs")
        git(self.base / "other", "push", "-q", "origin", "main")
        self.assertEqual(outgoing("origin", old), (0, 1))
        # The name got another address, for everything or only for a push.
        git(self.repo, "push", "-q", "fork", "main")
        self.assertEqual(outgoing("fork", old), (0, 0))
        everything = int(git(self.repo, "rev-list", "--count", "HEAD"))
        git(self.repo, "remote", "set-url", "--push", "fork", empty)
        self.assertEqual(outgoing("fork", old), (1, everything))
        git(self.repo, "remote", "set-url", "origin", empty)
        self.assertEqual(outgoing("origin", old), (1, everything))

    def test_severity_decides_what_fails(self):
        purl = "pkg:pypi/alpha@1.0"
        for severity, ids, code in (
            ("6.9", ["GHSA-1"], 0),
            ("0.0", ["GHSA-1"], 0),
            ("7.0", ["GHSA-1"], 1),
            ("", ["GO-1"], 1),
            ("", ["MAL-1"], 1),
        ):
            with self.subTest(severity=severity, ids=ids):
                groups = {purl: [{"ids": ids, "max_severity": severity}]}
                self.plan(groups=groups)
                result, out = self.run_check()
                self.assertEqual(result, code, out)
                self.assertIn(f"{ids[0]}, fixed in 9.9", out)
        self.assertEqual(self.run_check("--fail-on", "11")[0], 0)

    def test_a_scanner_that_finds_nothing_on_purpose_is_an_error(self):
        for changes, expected in (
            ({"planted_leaks": []}, "did not find a planted token"),
            ({"scan_state": "partial"}, "the secret scan failed"),
            ({"finds_planted": False}, "the vulnerability check missed"),
            ({"osv_exit": 127}, "the vulnerability check failed: could not load db"),
        ):
            with self.subTest(expected=expected):
                self.plan(**changes)
                code, out = self.run_check()
                self.assertEqual(code, 2, out)
                self.assertIn(expected, out)
                self.assertNotIn("OK:", out)

    def test_packages_without_exact_versions_fail_unless_accepted(self):
        text = '[project]\nname = "x"\ndependencies = ["beta"]\n'
        self.write("examples/one/pyproject.toml", text)
        self.commit()
        code, out = self.run_check()
        self.assertEqual(code, 1, out)
        self.assertIn("examples/one/pyproject.toml: beta; needs uv.lock", out)
        self.assertEqual(self.run_check("--unlocked-ok", "examples")[0], 0)
        self.assertEqual(self.run_check("--unlocked-ok", "exam")[0], 1)

    def test_the_commit_is_checked_not_the_working_files(self):
        self.write("requirements.txt", "alpha==1.0\nbeta\n")
        self.assertEqual(self.run_check()[0], 0)
        first = self.head()
        self.commit()
        self.assertEqual(self.run_check()[0], 1)
        code, out = self.run_check("--commit", first)
        self.assertEqual(code, 0, out)
        out = self.run_check("--since", first)[1]
        self.assertIn("0 found in 1 commits", out)
        self.assertEqual(self.calls("betterleaks")[-1][0][3], f"{first}..{self.head()}")

    def test_the_projects_own_package_is_not_looked_up(self):
        self.write("package.json", '{"name": "App", "version": "1.0.0"}')
        self.write("tests/fixture/package.json", '{"name": "beta", "version": "0.1"}')
        self.commit()
        bad = [{"ids": ["MAL-1"], "max_severity": ""}]
        purls = ("pkg:npm/app@1.0.0", "pkg:npm/beta@2.0.0")
        parts = [ALPHA, *([purl, "package-lock.json"] for purl in purls)]
        self.plan(parts=parts, groups=dict.fromkeys(purls, bad))
        out = self.run_check()[1]
        self.assertNotIn("vulnerable: app", out)
        # A sample that has the name of a real package does not hide that one.
        self.assertIn("vulnerable: beta 2.0.0", out)

    def test_an_exception_needs_a_reason_and_ends(self):
        self.plan(groups={ALPHA[0]: [{"ids": ["GHSA-1"], "max_severity": "9.0"}]})
        head = '[[IgnoredVulns]]\nid = "GHSA-1"\n'
        for text, code, expected in (
            ('reason = "why"\nignoreUntil = 2999-01-01\n', 0, "why (until 2999-01-01)"),
            (
                'reason = "why"\nignoreUntil = 2000-01-01T00:00:00Z\n',
                1,
                "ended on 2000",
            ),
            ("ignoreUntil = 2999-01-01\n", 1, "does not count without a reason"),
            ('reason = "why"\nignoreUntil = "2999"\n', 1, "is not a date"),
            ("[[IgnoredVulns\n", 2, "no readable"),
        ):
            with self.subTest(text=text):
                self.write("osv-scanner.toml", head + text)
                self.commit()
                result, out = self.run_check()
                self.assertEqual(result, code, out)
                self.assertIn(expected, out)
        self.plan()
        self.write("osv-scanner.toml", head + 'reason = "why"\n')
        self.commit()
        self.assertIn("GHSA-1 is no longer needed", self.run_check()[1])

    def test_a_missing_version_elsewhere_is_only_named(self):
        # A Go module in another folder of the repository, and a Gradle wrapper.
        jar = "gradle/wrapper/gradle-wrapper.jar"
        parts = [ALPHA, ["pkg:golang/example.com/lib", "app/go.mod"]]
        parts.append(["pkg:maven/gradle-wrapper/gradle-wrapper", jar])
        self.plan(parts=parts)
        code, out = self.run_check()
        self.assertEqual(code, 0, out)
        self.assertIn("  2 without a version, so not checked, such as example", out)

    def test_an_artifact_gets_its_own_sbom(self):
        (self.base / "app.tar").write_bytes(b"x")
        sbom = self.base / "sbom.cdx.json"
        artifact = str(self.base / "app.tar")
        code, out = self.run_check("--artifact", artifact, "--sbom", str(sbom))
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(sbom.read_text())["source"], f"file:{artifact}")
        self.run_check("--artifact", "docker:app", "--sbom", str(sbom))
        self.assertEqual(json.loads(sbom.read_text())["source"], "docker:app")
        # Syft would ask public registries for an image of this name.
        before = len(self.calls("syft"))
        code, out = self.run_check("--artifact", "dist/typo.tar")
        self.assertEqual((code, len(self.calls("syft"))), (2, before))
        self.assertIn("there is no dist/typo.tar", out)

    def test_a_shallow_clone_is_an_error(self):
        self.commit()
        clone = self.base / "clone"
        git(self.base, "clone", "-q", "--depth=1", f"file://{self.repo}", "clone")
        os.chdir(clone)
        code, out = self.run_check()
        self.assertEqual(code, 2)
        self.assertIn("fetch-depth: 0", out)

    def test_setup_adds_the_files_and_keeps_existing_ones(self):
        self.write(".github/keep")
        code, out = self.run_check("setup")
        self.assertEqual(code, 0, out)
        script = self.repo / "scripts/supply_chain.py"
        workflow = self.repo / ".github/workflows/supply-chain.yml"
        self.assertEqual(script.read_bytes(), (HERE / "supply_chain.py").read_bytes())
        self.assertIn("branches: [main]", workflow.read_text())
        self.assertIn("${{ !cancelled() }}", workflow.read_text())
        self.assertIn("unchanged: scripts/supply_chain.py", self.run_check("setup")[1])
        script.write_text("mine")
        workflow.write_text("mine")
        code, out = self.run_check("setup")
        self.assertEqual((code, script.read_text()), (1, "mine"))
        self.assertIn("kept: scripts/supply_chain.py already exists", out)
        self.assertIn("run `setup --update`", out)
        self.assertNotIn("Next: commit", out)
        self.run_check("setup", "--update")
        self.assertNotEqual(script.read_text(), "mine")
        self.assertEqual(workflow.read_text(), "mine")

    def test_the_workflow_checks_the_main_branch(self):
        self.write(".github/keep")
        git(self.repo, "checkout", "-q", "-b", "feature/x")
        self.run_check("setup")
        workflow = self.repo / ".github/workflows/supply-chain.yml"
        self.assertIn("branches: [main]", workflow.read_text())

    def test_setup_without_github_adds_no_workflow(self):
        self.assertEqual(self.run_check("setup")[0], 0)
        self.assertFalse((self.repo / ".github").exists())
        self.assertEqual(self.run_check("setup", "--github")[0], 0)
        self.assertTrue((self.repo / ".github/workflows/supply-chain.yml").is_file())


class ProjectFileTests(Base):
    def missing(self, *parts, accepted=()):
        """What is not checked, when the scanner read these packages."""
        supply_chain.make_readable(self.repo)
        read = []
        for purl, file in parts:
            version = purl.rsplit("@", 1)[1] if "@" in purl else ""
            named = supply_chain._kind_and_name(purl)
            read.append(supply_chain.Part(purl, *named, version, (file,)))
        return supply_chain.not_checked(self.repo, read, accepted)

    def test_node_projects(self):
        self.write("package.json", '{"name": "root", "devDependencies": {"a": "1"}}')
        wanted = '{"b": "^2", "@x/y": "1", "root": "1", "c": "workspace:*"}'
        self.write("packages/one/package.json", f'{{"dependencies": {wanted}}}')
        self.write("plain/package.json", '{"name": "no-packages"}')
        self.write("node_modules/z/package.json", '{"dependencies": {"z": "1"}}')
        self.assertEqual(
            [line.split(";")[0] for line in self.missing()],
            ["package.json: a", "packages/one/package.json: @x/y, b"],
        )
        lock = "package-lock.json"
        read = [("pkg:npm/a@1", lock), ("pkg:npm/b@2", lock)]
        scoped = ("pkg:npm/%40x/y@1", lock)
        self.assertEqual(self.missing(*read, scoped), [])
        # A lock file elsewhere does not count.
        other = [("pkg:npm/b@2", "other/yarn.lock"), scoped]
        self.assertIn("packages/one/package.json: b;", self.missing(read[0], *other)[0])

    def test_python_projects(self):
        text = '[project]\nname = "x"\ndependencies = ["A_b>=1", "x[c]"]\n'
        text += '[dependency-groups]\ndev = ["t", {include-group = "o"}]\n'
        text += "[tool.uv.sources]\nt = { workspace = true }\n"
        self.write("app/pyproject.toml", text)
        for file, count in (
            ("uv.lock", 0),
            ("app/requirements.txt", 0),
            ("app/requirements/base.txt", 0),
            ("docs/requirements.txt", 1),
        ):
            with self.subTest(file=file):
                self.assertEqual(len(self.missing(("pkg:pypi/a-b@1", file))), count)
        self.write("app/pyproject.toml", "[tool.poetry.dependencies]\npython = '3'\n")
        self.assertEqual(self.missing(), [])
        self.write("app/setup.py", "setup(install_requires=['a'])")
        self.assertIn("app/setup.py: its packages; needs", self.missing()[0])
        self.assertEqual(self.missing(("pkg:pypi/a@1", "app/requirements.txt")), [])

    def test_requirements_files_are_judged_one_by_one(self):
        text = (
            "# c\n-r other.txt\nA==1 \\\n    --hash=sha256:1\nb>=2; x == '1'\n./local\n"
        )
        self.write("requirements.txt", text)
        self.write("requirements/base.txt", "c==1.*\n")
        read = [("pkg:pypi/a@1", "requirements.txt"), ("pkg:pypi/b@2", "uv.lock")]
        self.assertEqual(
            [line.split(";")[0] for line in self.missing(*read)],
            ["requirements.txt: b", "requirements/base.txt: c"],
        )
        self.assertTrue(
            (self.repo / f"requirements/base.txt{supply_chain.RENAMED}").is_file()
        )
        accepted = ("requirements", "requirements.txt")
        self.assertEqual(self.missing(accepted=accepted), [])

    def test_packages_without_a_version(self):
        self.write(
            "pom.xml",
            "<project><parent><artifactId>p</artifactId></parent>"
            "<artifactId>app</artifactId></project>",
        )
        own, other = "pkg:maven/g/app", "pkg:maven/g/web"
        self.assertEqual(self.missing((own, "pom.xml")), [])
        found = self.missing((own, "pom.xml"), (other, "pom.xml"))
        self.assertEqual(found, ["pom.xml: 1 without a version, such as g/web"])
        self.assertEqual(self.missing((other, "pom.xml"), accepted=["pom.xml"]), [])

    def test_known_bad_packages_are_named_as_the_scanner_names_them(self):
        for kind, purl in supply_chain.KNOWN_BAD.items():
            self.assertEqual(supply_chain._kind_and_name(purl)[0], kind)
        name = supply_chain._kind_and_name
        self.assertEqual(name("pkg:npm/%40a/b@1.0?x=1"), ("npm", "@a/b"))
        self.assertEqual(name("pkg:pypi/A_b.c@1"), ("pypi", "a-b-c"))


class DownloadTests(Base):
    def fetch(self, data, digest=None):
        digest = digest or hashlib.sha256(data).hexdigest()
        system = supply_chain._system()
        tool = supply_chain.Tool("1.0", "o/r", (), {system: ("t.tar.gz", digest)})
        changes = {"PATH": "", "XDG_CACHE_HOME": str(self.base / "cache")}
        reply = mock.Mock(return_value=io.BytesIO(data))
        with (
            mock.patch.dict(os.environ, changes),
            mock.patch.dict(supply_chain.TOOLS, {"tool": tool}),
            mock.patch.object(supply_chain.urllib.request, "urlopen", reply),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            first = supply_chain.find_tool("tool", self.base, {})
            self.assertEqual(first, supply_chain.find_tool("tool", self.base, {}))
        reply.assert_called_once()
        return Path(first)

    def test_a_scanner_is_downloaded_once_and_checked(self):
        packed = io.BytesIO()
        with tarfile.open(fileobj=packed, mode="w:gz") as archive:
            info = tarfile.TarInfo("tool")
            info.size = 4
            archive.addfile(info, io.BytesIO(b"#!/x"))
        path = self.fetch(packed.getvalue())
        self.assertEqual(
            (path.read_bytes(), path.stat().st_mode & 0o777), (b"#!/x", 0o755)
        )

    def test_a_changed_download_is_refused(self):
        with self.assertRaisesRegex(supply_chain.CheckError, "SHA-256"):
            self.fetch(b"other", "0" * 64)
        self.assertFalse((self.base / "cache").exists())


if __name__ == "__main__":
    unittest.main()
