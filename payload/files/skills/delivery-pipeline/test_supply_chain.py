#!/usr/bin/env python3
"""Tests for supply_chain.py. Fake scanners stand in for the real ones."""

import contextlib
import hashlib
import io
import json
import os
import shutil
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
    if args[0] == "fs":
        texts = {{p: p.read_bytes() for p in Path(args[1]).rglob("*") if p.is_file()}}
        found = [
            {{
                "rule_id": "token",
                "match": {{}} if p.suffix == ".p12" else {{"fingerprint": "b1"}},
                "location": {{"path": str(p), "start_line": 2}},
            }}
            for p, text in texts.items()
            if b"TOKEN = " in text and plan["finds_binary"]
        ]
        if "--config" in args and plan["config"] == "binary":
            found = []
    else:
        planted = Path(args[1]).name == "planted"
        found = plan["planted_leaks"] if planted else plan["leaks"]
        if "--config" in args and plan["config"] == "broken":
            sys.exit("bad rule")
        if "--config" in args and plan["config"] == "all":
            found = []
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
            "config": "",
            "finds_binary": True,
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
        # A commit message is searched too, and has no path.
        for args, _ in self.calls("betterleaks"):
            if args[0] == "git":
                self.assertIn("merges,commit-messages", args)
        self.plan(leaks=[leak | {"location": {"start_line": 1}}])
        code, out = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn("github-pat in the commit message, commit aaaaaaaaaaaa,", out)

    def test_a_marker_in_the_line_does_not_accept_a_secret(self):
        self.write("a.py", "\nx = 1  # betterleaks:allow (sample)\n")
        self.commit()
        place = {"path": "a.py", "start_line": 2, "end_line": 2}
        leak = {"rule_id": "x", "attributes": {"git.sha": self.head()}}
        for path, count in (("a.py", 1), ("b.zip!a.py", 0)):
            with self.subTest(path=path):
                self.plan(leaks=[leak | {"location": place | {"path": path}}])
                code, out = self.run_check()
                self.assertEqual(code, 1, out)
                self.assertEqual(
                    out.count("  1 of these have a comment such as"), count
                )
                self.assertIn("If it is none, add its fingerprint to .betterleaks", out)

    def test_binary_files_are_searched_too(self):
        text = 'TOKEN = "x"\n'
        files = {
            "old.bin": b"\0" + text.encode(),
            "keys/new file.bin": b"\0" + text.encode() + b"2",
            "windows.ps1": text.encode("utf-16"),
            "text.py": text.encode(),
            "photo.PNG": b"\0" + text.encode(),
            "clean.bin": b"\0",
        }

        def commit(*names):
            for name in names:
                (self.repo / name).parent.mkdir(exist_ok=True)
                (self.repo / name).write_bytes(files[name])
            self.commit()
            return self.head()

        pushed = commit("old.bin")
        git(self.repo, "update-ref", "refs/remotes/origin/main", pushed)
        new = commit(*list(files)[1:])
        git(self.repo, "rm", "-q", "keys/new file.bin", "windows.ps1")
        self.commit()  # that does not take it out of the commits
        code, out = self.run_check("--outgoing", "origin")
        self.assertEqual(code, 1, out)
        self.assertIn("Secrets: 2 found in 2 commits", out)
        for name in ("keys/new file.bin", "windows.ps1"):
            said = f"secret: token in {name}, commit {new[:12]}, fingerprint b1"
            self.assertIn(said, out)
        code, out = self.run_check()
        self.assertIn("Secrets: 3 found in 4 commits", out)
        self.assertIn(f"token in old.bin, commit {pushed[:12]}", out)
        # They are never all on the disk together, and no path of that folder shows.
        before = len(self.calls("betterleaks"))
        with mock.patch.object(supply_chain, "BINARY_PORTION", 1):
            again = self.run_check()[1]
        self.assertEqual(sorted(again.splitlines()), sorted(out.splitlines()))
        scans = [args for args, _ in self.calls("betterleaks")[before:]]
        scans = [args[1] for args in scans if args[0] == "fs"]
        self.assertEqual(scans, ["."] * 6)
        with mock.patch.object(supply_chain, "BINARY_MAX", 1):
            out = self.run_check()[1]
        self.assertIn("Secrets: 0 found", out)
        self.assertIn("files over 0 MB were searched only if they are text", out)
        self.plan(finds_binary=False)
        code, out = self.run_check("--outgoing", "origin")
        self.assertEqual(code, 2, out)
        self.assertIn("did not find a token in a binary file", out)

    def test_a_kind_of_file_is_accepted_by_its_git_id(self):
        (self.repo / "test.p12").write_bytes(b"\0TOKEN = ")
        self.commit()
        found = git(self.repo, "rev-parse", "HEAD:test.p12")
        code, out = self.run_check()
        self.assertEqual(code, 1, out)
        self.assertIn(f"fingerprint {found}\n", out)
        self.write(".betterleaksignore", f"# {found[1:]}\n\n{found}\n")
        self.commit()
        code, out = self.run_check()
        self.assertEqual(code, 0, out)
        # Before a push too, also when the file is a link.
        git(self.repo, "mv", ".betterleaksignore", ".gitleaksignore")
        (self.repo / ".betterleaksignore").symlink_to(".gitleaksignore")
        self.commit()
        empty = self.remote("empty.git")
        code, out = self.run_check("--outgoing", empty)
        self.assertEqual(code, 0, out)
        self.assertIn("with the exceptions in .betterleaksignore", out)

    def test_exceptions_that_switch_the_scan_off_fail(self):
        self.write(".betterleaks.toml", "x")
        self.commit()
        off = "FAILED: correct .betterleaks.toml: its exceptions switch the secret scan off"
        for config, why in (
            ("broken", "the secret scan failed: bad rule"),
            ("all", "they hide a planted token"),
            ("binary", "they hide a planted token in a binary file"),
        ):
            for args in ((), ("--outgoing", "origin")):
                with self.subTest(config=config, args=args):
                    self.plan(config=config)
                    code, out = self.run_check(*args)
                    # Not 2, "could not look": a push would go on after that.
                    self.assertEqual(code, 1, out)
                    self.assertIn(f"{off}: {why}\n", out)
        # The first scan can have found something before that.
        self.plan(config="binary", leaks=[{"rule_id": "x", "attributes": {}}])
        code, out = self.run_check()
        self.assertEqual(code, 1, out)
        self.assertIn("FAILED: secret: x in the commit message", out)
        self.assertIn(off, out)
        self.plan(planted_leaks=[])
        code, out = self.run_check()
        self.assertEqual(code, 2, out)
        self.assertIn("did not find a planted token", out)

    def test_settings_that_extend_another_file(self):
        self.write(
            "cfg/base.toml", '[extend]\nuseDefault = true\npath = "cfg/a.toml"\n'
        )
        self.write("cfg/a.toml", "x = 1\n[[rules]]\npath = 'b'\n")
        text = "[[rules]]\npath = 'c'\n[extend]\n# ours\npath = 'cfg/base.toml' # why\n"
        self.write(".betterleaks.toml", text)
        tree, scratch = self.repo, self.base / "scratch"
        scratch.mkdir()
        first = supply_chain._scan_settings(tree / ".betterleaks.toml", tree, scratch)
        second = scratch / "exceptions-1.toml"
        self.assertEqual(
            first.read_text(), text.replace("'cfg/base.toml'", f'"{second}"')
        )
        self.assertIn(f'path = "{tree}/cfg/a.toml"\n', second.read_text())
        # Settings that extend nothing in the project stay as they are.
        self.write(".betterleaks.toml", "[[rules]]\npath = 'cfg/base.toml'\n")
        same = supply_chain._scan_settings(tree / ".betterleaks.toml", tree, scratch)
        self.assertEqual(same, tree / ".betterleaks.toml")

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
        # Nor for the files of the commit, which were not changed.
        shutil.rmtree(self.base / "partial")
        git(self.base, *partial[:-2], "--no-checkout", *partial[-2:])
        message = ("commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "new")
        new = git(self.base / "partial", *message).strip()
        git(self.base / "partial", "update-ref", "HEAD", new)
        os.chdir(self.base / "partial")
        before = git(self.base / "partial", "count-objects", "-v")
        self.assertEqual(self.outgoing("origin"), (0, 1))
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
        said = f"--revision {first}..{self.head()} "
        self.assertIn(said, " ".join(self.calls("betterleaks")[-2][0]))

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
        code, out = self.run_check("setup", "--github")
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
        git(self.repo, "checkout", "-q", "-b", "feature/x")
        self.run_check("setup", "--github")
        workflow = self.repo / ".github/workflows/supply-chain.yml"
        self.assertIn("branches: [main]", workflow.read_text())

    def test_only_the_user_wants_a_workflow_on_github(self):
        git(self.repo, "remote", "add", "origin", "https://github.com/x/y.git")
        self.write(".github/keep")
        code, out = self.run_check("setup")
        self.assertEqual(code, 0, out)
        workflow = self.repo / ".github/workflows/supply-chain.yml"
        self.assertFalse(workflow.exists())
        self.assertIn(
            "written: .github/workflows", self.run_check("setup", "--github")[1]
        )
        # One that is there stays.
        self.assertIn("unchanged: .github/workflows", self.run_check("setup")[1])


# The project's command for all checks in each language: it notes how it was started,
# and fails when a file "broken" is there.
PYTHON_CHECK = """\
import os, sys
with open(os.environ["LOG"], "a") as log:
    print("check", *sys.argv[1:], file=log)
sys.exit(os.path.exists("broken"))
"""
SHELL_CHECK = 'echo "check $*" >>"$LOG"\ntest ! -e broken\n'
NODE_CHECK = """\
fs.appendFileSync(process.env.LOG, ["check", ...process.argv.slice(2)].join(" ") + "\\n");
process.exit(fs.existsSync("broken") ? 1 : 0);
"""
POWERSHELL_CHECK = """\
param([switch]$Full)
Add-Content $env:LOG ("check" + $(if ($Full) { " --full" }))
exit [int](Test-Path broken)
"""
# Stands in for scripts/supply_chain.py: a file "leak" is a secret.
FAKE_SCAN = """\
import os, sys
with open(os.environ["LOG"], "a") as log:
    print("scan", *sys.argv[1:], sys.stdin.read(), file=log)
sys.exit(os.path.exists("leak"))
"""
# Stands in for Git LFS, which gets the list of pushed refs like a hook.
FAKE_LFS = """\
#!/bin/sh
{ echo "lfs $*"; cat; } >>"$LOG"
test ! -e unreachable
"""


class HookTests(Base):
    def setUp(self):
        super().setUp()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.base, "init", "-q", "--bare", "shared.git")
        git(self.repo, "remote", "add", "origin", str(self.base / "shared.git"))
        self.log = self.base / "log"
        self.hook = self.repo / ".githooks/pre-push"

    def check_file(self, name, text, mode=0o644):
        self.write(name, text)
        (self.repo / name).chmod(mode)

    def commit(self, name):
        self.write(name, name)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", name)
        return git(self.repo, "rev-parse", "HEAD")

    def set_up(self):
        """A project with the hook turned on, and its first commit."""
        self.check_file("scripts/check", "#!/bin/sh\n" + SHELL_CHECK, 0o755)
        code, out = self.run_check("setup", "--hook")
        self.assertEqual(code, 0, out)
        self.write("scripts/supply_chain.py", FAKE_SCAN)
        git(self.repo, "config", "--local", "core.hooksPath", ".githooks")
        return self.commit("one")

    def push(self, *args, folder=None, path=None):
        """The exit code of a push, its output, and what the hook ran."""
        self.log.write_text("")
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        # PowerShell writes into the home folder, and sends when it was used.
        env |= {"HOME": str(self.base), "POWERSHELL_TELEMETRY_OPTOUT": "1"}
        # It needs no ICU library then, which can be one of the user only.
        env |= {"DOTNET_SYSTEM_GLOBALIZATION_INVARIANT": "1"}
        result = subprocess.run(
            ["git", "push", *args],
            cwd=folder or self.repo,
            env=env | {"LOG": str(self.log), "PATH": path or os.environ["PATH"]},
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        ran = [line.rstrip() for line in self.log.read_text().splitlines()]
        return result.returncode, result.stderr, ran

    def scan(self, sha, remote="origin"):
        return f"scan --commit {sha} --outgoing {remote}"

    AS_THEY_ARE = "the checks passed with the files that are here now"

    def test_a_push_is_scanned_and_checked_once(self):
        first = self.set_up()
        code, out, ran = self.push("origin", "main")
        self.assertEqual((code, ran), (0, [self.scan(first), "check --full"]), out)
        self.assertNotIn("pre-push:", out)
        # Another name for the same commit does not need a second look.
        second = self.commit("two")
        git(self.repo, "tag", "-a", "v1", "-m", "v1")
        code, out, ran = self.push("origin", "main", "v1", "main:new")
        self.assertEqual((code, ran), (0, [self.scan(second), "check --full"]), out)
        self.assertNotIn("pre-push:", out)
        # From a folder of the project, to an address instead of a name.
        third, address = self.commit("three"), str(self.base / "shared.git")
        code, out, ran = self.push(address, "main", folder=self.repo / "scripts")
        self.assertEqual(ran, [self.scan(third, address), "check --full"], out)
        self.assertEqual(code, 0, out)

    def test_a_new_branch_that_is_not_checked_out_is_pushed_with_a_note(self):
        first = self.set_up()
        git(self.repo, "branch", "old")
        second = self.commit("two")
        code, out, ran = self.push("origin", "old")
        self.assertEqual((code, ran), (0, [self.scan(first), "check --full"]), out)
        self.assertEqual(out.count(self.AS_THEY_ARE), 1)
        git(self.repo, "checkout", "-q", "old")
        other = self.commit("other")
        git(self.repo, "checkout", "-q", "main")
        code, out, ran = self.push("origin", "main", "old")
        scans = [self.scan(second), self.scan(other)]
        self.assertEqual((code, sorted(ran)), (0, sorted([*scans, "check --full"])))
        self.assertEqual(ran[-1], "check --full")
        self.assertEqual(out.count(self.AS_THEY_ARE), 1)

    def test_older_commits_are_scanned_with_the_newest(self):
        self.set_up()
        git(self.repo, "tag", "v1")
        self.commit("two")
        git(self.repo, "tag", "-a", "v2", "-m", "v2")
        third = self.commit("three")
        code, out, ran = self.push("origin", "v1", "main", "v2")
        self.assertEqual((code, ran), (0, [self.scan(third), "check --full"]), out)
        self.assertNotIn(self.AS_THEY_ARE, out)
        # Only here does the one come after the other; the scan sees two histories.
        git(self.repo, "checkout", "-q", "--orphan", "older")
        older = self.commit("four")
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "replace", "--graft", git(self.repo, "rev-parse", "v1"), older)
        fourth = self.commit("five")
        ran = self.push("origin", "main", "older")[2]
        self.assertEqual(
            sorted(ran[:-1]), sorted([self.scan(fourth), self.scan(older)])
        )

    def test_a_source_with_spaces_is_understood(self):
        self.set_up()
        commit = self.commit("fix 0 x")
        self.commit("next")
        code, out, ran = self.push("origin", "HEAD^{/fix 0 x}:refs/heads/fix")
        self.assertEqual((code, ran), (0, [self.scan(commit), "check --full"]), out)

    def test_git_lfs_uploads_after_the_checks(self):
        first = self.set_up()
        # Only these programs are there, so Git LFS is not.
        programs = self.base / "bin"
        programs.mkdir()
        for name in ("git", "sh", "cat", "python3"):
            (programs / name).symlink_to(shutil.which(name) or name)
        path = str(programs)
        self.write("art/.gitattributes", "# *.psd filter=lfs\n")
        self.commit("two")
        self.assertEqual(self.push("origin", "main", path=path)[0], 0)
        self.write("art/.gitattributes", "*.psd filter=lfs diff=lfs merge=lfs -text\n")
        third = self.commit("three")
        failed = "stopped the push: Git LFS did not upload the files of this repository"
        code, out, ran = self.push("origin", "main:new", path=path)
        self.assertEqual((code, ran), (1, [self.scan(third), "check --full"]))
        self.assertIn(f"{failed}. Is git-lfs installed?", out)
        (programs / "git-lfs").write_text(FAKE_LFS)
        (programs / "git-lfs").chmod(0o755)
        lfs = f"lfs pre-push origin {self.base / 'shared.git'}"
        listed = f"refs/heads/main {third} refs/heads/new {'0' * 40}"
        code, out, ran = self.push("origin", "main:new", path=path)
        expected = [self.scan(third), "check --full", lfs, listed]
        self.assertEqual((code, ran), (0, expected), out)
        # The pushed commit does not have the rule, but the files here do.
        code, out, ran = self.push("origin", f"{first}:refs/heads/old", path=path)
        self.assertEqual((code, ran[2:3]), (0, [lfs]), out)
        # The files here do not have the rule, but the pushed commit does.
        git(self.repo, "rm", "-q", "art/.gitattributes")
        self.commit("four")
        code, out, ran = self.push("origin", "main", "HEAD^:refs/heads/x", path=path)
        self.assertEqual((code, ran[2:3]), (0, [lfs]), out)
        self.write("unreachable")
        code, out, ran = self.push("origin", "HEAD^:refs/heads/y", path=path)
        self.assertEqual((code, ran[2:3]), (1, [lfs]))
        self.assertIn(failed, out)
        (self.repo / "unreachable").unlink()
        # Only a commit before the pushed one has the rule.
        self.write("art/.gitattributes", "*.psd filter=lfs diff=lfs merge=lfs -text\n")
        self.commit("five")
        git(self.repo, "rm", "-q", "art/.gitattributes")
        self.commit("six")
        code, out, ran = self.push("origin", "main", path=path)
        self.assertEqual((code, ran[2:3]), (0, [lfs]), out)
        self.commit("seven")
        code, out, ran = self.push("origin", "main", path=path)
        self.assertEqual((code, ran[2:]), (0, []), out)

    def test_files_that_are_not_committed_are_named(self):
        self.set_up()
        self.push("origin", "main")
        for name in ("one", "untracked"):
            with self.subTest(name=name):
                self.commit("next " + name)
                self.write(name, "changed")
                code, out, ran = self.push("origin", "main")
                self.assertEqual((code, len(ran)), (0, 2), out)
                self.assertEqual(out.count(self.AS_THEY_ARE), 1)
                self.assertRegex(out, rf"(?m)^(remote: )? ?(M|\?\?) {name}$")
                git(self.repo, "checkout", "-q", "--", "one")

    def test_a_repair_that_is_not_committed_does_not_count(self):
        self.set_up()
        for name in ("broken", "two words", "å", 'a"b\tc', "new\nline", "-x", ":(top)"):
            with self.subTest(name=name):
                self.commit(name)
                self.write(name, "repaired")
                code, out, ran = self.push("origin", "main")
                self.assertEqual((code, len(ran)), (1, 1), out)
                self.assertIn("stopped the push: commit or stash these first", out)
                self.assertIn(name, out)
                git(self.repo, "--literal-pathspecs", "rm", "-qf", "--", name)
                self.commit("next")
        self.commit("broken")
        git(self.repo, "mv", "broken", "repaired")
        code, out, ran = self.push("origin", "main")
        self.assertEqual((code, len(ran)), (1, 1), out)
        self.assertRegex(out, r"(?m)^(remote: )?broken$")

    def test_a_repair_counts_for_each_remote_on_its_own(self):
        self.set_up()
        for name in ("deploy", "mirror"):
            git(self.base, "init", "-q", "--bare", f"{name}.git")
            git(self.repo, "remote", "add", name, str(self.base / f"{name}.git"))
        self.push("deploy", "main")
        self.commit("later")
        self.assertEqual(self.push("origin", "main")[0], 0)
        self.write("later", "repaired")
        code, out, ran = self.push("deploy", "main")  # only origin has it
        self.assertEqual((code, len(ran)), (1, 1), out)
        self.assertIn("stopped the push: commit or stash these first", out)
        code, out, ran = self.push("origin", "main:new")
        self.assertEqual((code, len(ran)), (0, 2), out)
        # Nothing is known about this one, so what the others have counts.
        self.assertEqual(self.push("mirror", "main")[0], 0)

    def test_a_failure_stops_the_push(self):
        self.set_up()
        self.push("origin", "main")
        before = git(self.base / "shared.git", "for-each-ref")
        commit = self.commit("broken")
        code, out, ran = self.push("origin", "main")
        self.assertEqual((code, ran), (1, [self.scan(commit), "check --full"]))
        self.assertIn("stopped the push: ./scripts/check --full failed", out)
        commit = self.commit("leak")
        code, out, ran = self.push("origin", "main")
        self.assertEqual((code, ran), (1, [self.scan(commit)]))
        failed = f"stopped the push: scripts/supply_chain.py failed for commit {commit}"
        self.assertIn(failed, out)
        self.assertEqual(git(self.base / "shared.git", "for-each-ref"), before)

    def test_a_deletion_runs_nothing(self):
        self.set_up()
        self.push("origin", "main", "main:old", "main:older")
        self.commit("broken")
        code, out, ran = self.push("origin", "--delete", "old")
        self.assertEqual((code, ran), (0, []), out)
        # Together with a commit, only that one counts.
        code, out, ran = self.push("origin", ":older", "main")
        self.assertEqual((code, len(ran)), (1, 2), out)

    def test_git_in_the_checks_does_not_meet_this_repository(self):
        self.set_up()
        text = '#!/bin/sh\nmkdir "$HOME/other" && cd "$HOME/other" && git init -q\n'
        self.check_file("scripts/check", text, 0o755)
        self.commit("two")
        git(self.repo, "worktree", "add", "-q", str(self.base / "linked"), "-b", "x")
        code, out, _ = self.push("origin", "x", folder=self.base / "linked")
        self.assertEqual(code, 0, out)
        self.assertTrue((self.base / "other/.git").is_dir())

    def test_each_kind_of_command_for_all_checks(self):
        full, commonjs = " --full", 'const fs = require("fs");\n'
        shell, module = "scripts/check.sh", 'import fs from "node:fs";\n'
        kinds = (
            ("scripts/check", "#!/bin/sh\n" + SHELL_CHECK, "./scripts/check" + full),
            (shell, "#!/usr/bin/env bash\n" + SHELL_CHECK, f"bash {shell}{full}"),
            (shell, "#!/bin/bash -eu\n" + SHELL_CHECK, f"bash -eu {shell}{full}"),
            (shell, "#!/bin/sh -e\n" + SHELL_CHECK, f"sh -e {shell}{full}"),
            (shell, "#!/bin/dash -e\n" + SHELL_CHECK, f"dash -e {shell}{full}"),
            (shell, "#!/usr/bin/env zsh\n" + SHELL_CHECK, f"zsh {shell}{full}"),
            (shell, SHELL_CHECK, f"sh {shell}{full}"),
            ("scripts/check.py", PYTHON_CHECK, f"python3 scripts/check.py{full}"),
            (
                "scripts/check.ps1",
                POWERSHELL_CHECK,
                "pwsh -NoProfile -File scripts/check.ps1 -Full",
            ),
            ("scripts/check.mjs", module + NODE_CHECK, f"node scripts/check.mjs{full}"),
            ("scripts/check.js", commonjs + NODE_CHECK, f"node scripts/check.js{full}"),
        )
        self.set_up()
        (self.repo / "scripts/check").unlink()
        for number, (name, text, command) in enumerate(kinds):
            with self.subTest(command=command):
                self.hook.unlink()
                self.check_file(name, text, 0o755 if name == "scripts/check" else 0o644)
                out = self.run_check("setup", "--hook")[1]
                self.assertIn("written: .githooks/pre-push", out)
                line = f'\n    {command}\n) </dev/null || stop "{command} failed"\n'
                self.assertIn(line, self.hook.read_text())
                self.commit(f"work {number}")
                # Not every computer has PowerShell and Node.
                if shutil.which(command.split()[0]):
                    code, out, ran = self.push("origin", "main")
                    self.assertEqual((code, ran[1:]), (0, ["check --full"]), out)
                    self.commit("broken")
                    code, out, ran = self.push("origin", "main")
                    self.assertEqual((code, ran[1:]), (1, ["check --full"]), out)
                    self.assertIn(f"stopped the push: {command} failed", out)
                    (self.repo / "broken").unlink()
                (self.repo / name).unlink()

    def test_without_one_clear_command_nothing_is_written(self):
        again = "then repeat this"
        none = (
            "nothing written: there is no command for all checks. Write scripts/check"
        )
        self.write("scripts/check/one.sh")
        code, out = self.run_check("setup", "--hook")
        self.assertEqual(code, 1)
        self.assertIn(none, out)
        self.assertIn(again, out)
        shutil.rmtree(self.repo / "scripts/check")
        self.write("scripts/check")
        code, out = self.run_check("setup", "--hook")
        self.assertEqual(code, 1)
        self.assertIn(f"Run `chmod +x scripts/check`, {again}", out)
        self.write("scripts/check.py")
        code, out = self.run_check("setup", "--hook")
        self.assertEqual(code, 1)
        self.assertIn(f": scripts/check, scripts/check.py. Keep one, {again}", out)
        self.assertFalse((self.repo / ".githooks").exists())
        self.assertFalse((self.repo / "scripts/supply_chain.py").exists())

    def test_a_different_hook_stays(self):
        self.check_file("scripts/check", "#!/bin/sh\n", 0o755)
        code, out = self.run_check("setup", "--hook")
        self.assertEqual(code, 0, out)
        self.assertIn("written: .githooks/pre-push\n", out)
        on = "git config --local core.hooksPath .githooks"
        self.assertIn(f"turns the hook on with `{on}`", out)
        self.assertIn(f"`Once after cloning: {on}`", out)
        # Only the user turns it on.
        self.assertNotIn("hookspath", git(self.repo, "config", "--list", "--local"))
        code, out = self.run_check("setup", "--hook")
        self.assertEqual(code, 0, out)
        self.assertIn("unchanged: .githooks/pre-push\n", out)
        self.assertNotIn("Next:", out)
        # Git leaves out a hook that is not executable.
        self.hook.chmod(0o644)
        self.assertIn("written: .githooks", self.run_check("setup", "--hook")[1])
        self.assertTrue(os.access(self.hook, os.X_OK))
        # An old file can have another encoding.
        self.hook.write_bytes(b"# pr\xfcfe\n")
        for options in (("--hook",), ("--hook", "--update")):
            code, out = self.run_check("setup", *options)
            self.assertEqual((code, self.hook.read_bytes()), (1, b"# pr\xfcfe\n"))
            self.assertIn("kept: .githooks/pre-push already exists and is differ", out)
            self.assertIn("remove yours and repeat this", out)
        self.assertNotIn("pre-push:", self.run_check("setup")[1])
        self.hook.unlink()
        (self.repo / "scripts/check").unlink()
        check = self.repo / "scripts/check.sh"
        check.write_bytes(b"#!/bin/sh -e\n# pr\xfcfe\n")
        self.run_check("setup", "--hook")
        self.assertIn("\n    sh -e scripts/check.sh --full\n", self.hook.read_text())

    def test_the_hook_starts_in_a_clone_with_other_line_ends(self):
        self.write(".gitattributes", "* text=auto eol=crlf\n")
        self.write("scripts/.gitattributes", "*.bin -text\n")
        # Another clone does not have the user's own rules.
        own = self.base / "own"
        own.write_text("*check eol=lf\npre-push eol=lf\n")
        git(self.repo, "config", "core.attributesFile", str(own))
        self.check_file("scripts/check", "#!/bin/sh\n" + SHELL_CHECK, 0o755)
        code, out = self.run_check("setup", "--hook")
        self.assertEqual(code, 1)
        self.assertIn("written: .githooks/.gitattributes\n", out)
        rule = "check text eol=lf"
        kept = "kept: scripts/.gitattributes already exists and is different; add the"
        self.assertIn(f"{kept} line `{rule}` to it\n", out)
        self.write("scripts/.gitattributes", f"*.bin -text\n{rule}\n")
        code, out = self.run_check("setup", "--hook")
        self.assertEqual((code, out.count("unchanged: ")), (0, 2), out)
        self.assertNotIn(".gitattributes", out)
        self.write("scripts/supply_chain.py", FAKE_SCAN)
        self.commit("one")
        git(self.repo, "push", "-q", "origin", "main")
        git(self.base, "clone", "-q", "-b", "main", "shared.git", "clone")
        clone = self.base / "clone"
        self.assertIn(b"\r\n", (clone / "scripts/supply_chain.py").read_bytes())
        git(clone, "config", "core.hooksPath", ".githooks")
        code, out, ran = self.push("origin", "main:new", folder=clone)
        self.assertEqual((code, ran[1:]), (0, ["check --full"]), out)
        # Another program than a shell is only named.
        (self.repo / "scripts/.gitattributes").unlink()
        git(self.repo, "rm", "-q", "--cached", "scripts/.gitattributes")
        (self.repo / "scripts/supply_chain.py").unlink()
        self.hook.unlink()
        self.check_file("scripts/check", "#!/usr/bin/env python3\n", 0o755)
        code, out = self.run_check("setup", "--hook")
        self.assertEqual(code, 0, out)
        self.assertIn(f"does not start without the line `{rule}` in scripts/.gita", out)
        self.assertFalse((self.repo / "scripts/.gitattributes").exists())

    def test_the_hook_stays_executable_where_git_does_not_see_it(self):
        self.check_file("scripts/check", "#!/bin/sh\n", 0o755)
        self.assertNotIn("--chmod", self.run_check("setup", "--hook")[1])
        self.hook.unlink()
        git(self.repo, "config", "core.fileMode", "false")
        out = self.run_check("setup", "--hook")[1]
        command = "git add --chmod=+x .githooks/pre-push scripts/check"
        self.assertIn(f"use `{command}`.", out)
        git(self.repo, *command.split()[1:])
        git(self.repo, "add", "-A")
        listed = git(self.repo, "ls-files", "--stage").splitlines()
        modes = {line.split("\t")[1]: line.split()[0] for line in listed}
        self.assertEqual(modes[".githooks/pre-push"], "100755")
        self.assertEqual(modes["scripts/check"], "100755")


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
