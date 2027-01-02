#!/usr/bin/env python3
"""Tests for pipeline.py. Small shell scripts stand in for the tools and the checks."""

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import pipeline  # noqa: E402

GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
JS, PYTHON, GO, RUST = "JavaScript/TypeScript", "Python", "Go", "Rust"
# What a real tool would notice in the planted files: kind of mistake -> text.
SIGNS = {
    JS: {
        "types": "canary: string = 1",
        "strict types": "(one, two)",
        "linter": "debugger",
        "format": "canary=1",
        "swallowed errors": "catch {}",
        "unawaited promises": "Promise.resolve(1);",
        "unawaited library promises": 'readFile("canary.txt")',
        "swallowed promise errors": ".catch(() => {})",
        "commands built from input": "execSync(`ls",
        "tests": "throw new Error()",
        "skipped tests": "test.skip(",
    },
    PYTHON: {
        "types": "CANARY: str = 1",
        "strict types": "def canary(value)",
        "linter": "import os",
        "format": "CANARY=1",
        "swallowed errors": "except Exception:",
        "commands built from input": "shell=True",
        "tests": "raise AssertionError",
    },
    GO: {
        "types": "Canary string = 1",
        "linter": 'os.Remove("x"); err != nil {',
        "format": "Canary=1",
        "swallowed errors": "file.Close()",
        "tests": "t.Fatal()",
    },
    RUST: {
        "types": "i32 = true",
        "linter": "return;",
        "format": "main(){}",
        "tests": "panic!()",
    },
}
PROJECTS = {
    JS: {
        "package.json": '{"name": "shop"}',
        "src/shop.ts": "export const one = 1;\n",
        "src/shop.test.ts": 'import { test } from "vitest";\ntest("one", () => {});\n',
    },
    PYTHON: {
        "pyproject.toml": '[project]\nname = "shop"\n',
        "src/shop/main.py": "ONE = 1\n",
        "tests/test_main.py": "def test_one():\n    assert True\n",
    },
    GO: {
        "go.mod": "module example.invalid/shop\n",
        "price/price.go": "package price\n\nvar One = 1\n",
        "price/price_test.go": "package price\n",
    },
    RUST: {
        "Cargo.toml": '[package]\nname = "shop"\n',
        "src/main.rs": "fn main() {}\n\n#[test]\nfn one() {}\n",
    },
}


# What the checks of the text in every project notice in the planted files.
TEXT_SIGNS = {"whitespace check": "at the end ", "link check": "canary-missing.md"}
TEXT_ROWS = {
    "whitespace": ("python3 scripts/check_text.py whitespace", "fast"),
    "links": ("python3 scripts/check_text.py links", "fast"),
}

# Projects in the languages whose tools come with the computer, and what their real tools
# notice in the planted files.
OTHER_PROJECTS = {
    "PowerShell": {
        "src/Shop.ps1": "function Get-Shop {\n    1\n}\n",
        "tests/Shop.Tests.ps1": "Describe 'Get-Shop' {\n    It 'is one' {\n"
        "        Get-Shop | Should -Be 1\n    }\n}\n",
    },
    "Bicep": {
        "main.bicep": "param location string\n\noutput where string = location\n",
        "modules/store.bicep": "output name string = 'store'\n",
    },
    "Dockerfile": {"Dockerfile": "FROM alpine:3.20\n"},
    "Shell": {
        "src/run.sh": "#!/bin/sh\necho run\n",
        "src/lib.sh": "#!/bin/sh\necho lib\n",
    },
    ".NET": {
        "Shop.slnx": "<Solution />\n",
        "src/Shop/Shop.csproj": '<Project Sdk="Microsoft.NET.Sdk" />\n',
        # What `dotnet new` writes begins with a byte order mark.
        "src/Shop/Class1.cs": "\ufeffnamespace Shop;\n\npublic class Class1\n{\n}\n",
        "tests/Shop.Tests/Shop.Tests.csproj": '<Project Sdk="Microsoft.NET.Sdk" />\n',
        "tests/Shop.Tests/UnitTest1.cs": "\ufeffnamespace Shop.Tests;\n\n"
        "public class UnitTest1\n{\n    [Fact]\n    public void Test1()\n    {\n    }\n}\n",
    },
    "Blood": {
        "package.blood": 'Package { name: "shop" }\n',
        "src/shop.blood": "namespace shop\n\npub fn one() -> i64 {\n    1\n}\n",
        "src/shop_tests.blood": 'namespace shop\n\ntest "is one" {\n'
        "    assert one() == 1\n}\n",
    },
}
OTHER_SIGNS = {
    "PowerShell": {"swallowed errors": "catch {}", "tests": "Should -BeFalse"},
    "Bicep": {"types": "int = 'one'", "linter": "var canary = 1"},
    "Dockerfile": {"linter": "MAINTAINER"},
    "Shell": {"linter": "-n $CANARY"},
    ".NET": {
        "types": 'Value = "one"',
        "linter": "var unused",
        "format": "^public const",
        "tests": "InvalidOperationException",
    },
    "Blood": {"types": '"one"', "linter": "let unused", "tests": "assert one == 2"},
}


def sign_check(
    signs: dict[str, str], full: tuple[str, ...] = (), where: str = "."
) -> str:
    """A check that notices these texts where it looks, and those named in `full` only
    with --full; a sign that begins with ^ is a pattern. It also notices the mistakes in
    the text of the project, everywhere."""
    lines = ["#!/bin/sh", 'cd "$(dirname "$0")/.."']
    for kind, sign in (signs | TEXT_SIGNS).items():
        only = '[ "$1" = --full ] && ' if kind in full else ""
        found = "E" if sign.startswith("^") else "F"
        sign = sign.replace("'", "'\\''")
        place = "." if kind in TEXT_SIGNS else where
        search = f"grep -rn{found} --exclude-dir=scripts --exclude-dir=.git -- '{sign}'"
        lines.append(f"{only}{search} {place} && exit 1")
    return "\n".join([*lines, "exit 0", ""])


def state(root: Path) -> str:
    """Everything in a folder, to see that nothing changed."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        digest.update(f"{path.relative_to(root)} {path.lstat().st_mode}".encode())
        if path.is_symlink():
            digest.update(os.readlink(path).encode())
        elif path.is_file():
            digest.update(path.read_bytes())
    return digest.hexdigest()


class PipelineTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name).resolve()
        self.root = self.temp / "shop"
        self.root.mkdir()
        env = {"HOME": str(self.temp), "GIT_CONFIG_GLOBAL": os.devnull}
        env["PATH"] = os.environ.get("PATH", os.defpath)
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        # The libraries of this computer do not matter: ICU is there.
        self.cache = self.temp / "ld.so.cache"
        self.cache.write_text("/usr/lib/libicuuc.so.78\0", encoding="utf-8")
        scan = pipeline.SCAN["without_icu"].__globals__  # the scan's own globals
        patch = mock.patch.dict(scan, {"LOADER_CACHE": str(self.cache)})
        patch.start()
        self.addCleanup(patch.stop)

    def write(self, files: dict[str, str], root: Path | None = None) -> None:
        for name, text in files.items():
            path = (root or self.root) / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            if text.startswith("#!"):
                path.chmod(0o755)

    def read(self, name: str) -> str:
        return (self.root / name).read_text(encoding="utf-8")

    def git(self, *args: str, root: Path | None = None) -> str:
        command = [*GIT, *args]
        done = subprocess.run(
            command, cwd=root or self.root, check=True, capture_output=True, text=True
        )
        return done.stdout

    def call(self, *args: str, root: Path | None = None) -> tuple[int, str]:
        old, output = os.getcwd(), io.StringIO()
        handlers = {
            name: signal.getsignal(name) for name in (signal.SIGTERM, signal.SIGINT)
        }
        os.chdir(root or self.root)
        try:
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                code = pipeline.main(list(args))
        finally:
            os.chdir(old)
            for name, handler in handlers.items():
                signal.signal(name, handler)
        return code, output.getvalue()

    def setup_text(self, *args: str) -> str:
        code, text = self.call("setup", *args)
        self.assertEqual(code, 0, text)
        return text

    def table(self) -> dict[str, tuple[str, ...]]:
        """The checks in the written scripts/check: name -> command, level, folder."""
        found: dict[str, object] = {"__name__": "check", "__file__": "scripts/check"}
        exec(self.read("scripts/check"), found)  # our own template
        return {row[0]: tuple(row[1:]) for row in found["CHECKS"]}  # type: ignore

    def commands(self) -> list[str]:
        found: dict[str, object] = {"__name__": "check", "__file__": "scripts/check"}
        exec(self.read("scripts/check"), found)  # our own template
        return [row[1] for row in found["CHECKS"]]  # type: ignore


class ProveTest(PipelineTest):
    def prove(self, *, root: Path | None = None) -> tuple[int, str]:
        # Not where the trials of the user's own projects are.
        self.trials.mkdir(exist_ok=True)
        with mock.patch.object(pipeline.tempfile, "tempdir", str(self.trials)):
            return self.call("prove", root=root)

    @property
    def trials(self) -> Path:
        return self.temp / "trials"

    def test_an_honest_check_passes_for_each_language(self) -> None:
        for language, files in PROJECTS.items():
            with self.subTest(language=language):
                root = self.temp / language.partition("/")[0]
                check = {"scripts/check": sign_check(SIGNS[language])}
                self.write(files | check, root)
                before = state(root)
                code, text = self.prove(root=root)
                self.assertEqual(code, 0, text)
                for kind in SIGNS[language]:
                    name = "tests" if kind == "tests" else f"{kind} for {language}"
                    self.assertIn(f"stopped      {name}", text)
                count = len(SIGNS[language]) + len(TEXT_SIGNS)
                self.assertIn(f"stops {count} of {count} mistakes", text)
                self.assertEqual(state(root), before)

    def test_it_names_the_one_mistake_that_gets_through(self) -> None:
        hints = {
            (JS, "types"): "tsc -b",
            (JS, "strict types"): '"strict": true',
            (JS, "linter"): "--deny-warnings",
            (JS, "swallowed errors"): "noEmptyBlockStatements",
            (JS, "unawaited promises"): "--type-aware",
            (JS, "unawaited library promises"): "misses library promises",
            (JS, "swallowed promise errors"): "no-empty-function",
            (JS, "commands built from input"): "scripts/no-shell.grit",
            (JS, "skipped tests"): "noSkippedTests",
            (PYTHON, "swallowed errors"): "S110",
            (PYTHON, "commands built from input"): "S602",
            (GO, "swallowed errors"): "go tool errcheck",
            (GO, "format"): "gofmt -l ends with 0",
            (GO, "linter"): "staticcheck with SA9003",
            (RUST, "linter"): "-D warnings",
        }
        for language, signs in SIGNS.items():
            root = self.temp / language.partition("/")[0]
            self.write(PROJECTS[language], root)
            for kind in signs:
                with self.subTest(language=language, kind=kind):
                    less = {k: text for k, text in signs.items() if k != kind}
                    self.write({"scripts/check": sign_check(less)}, root)
                    code, text = self.prove(root=root)
                    self.assertEqual(code, 1, text)
                    name = "tests" if kind == "tests" else f"{kind} for {language}"
                    self.assertEqual(text.count("NOT "), 1, text)
                    self.assertIn(f"NOT STOPPED  {name}", text)
                    self.assertIn(f"Not wanted: {name}\n", text)
                    self.assertIn(hints.get((language, kind), f"- {name}: "), text)

    def test_a_hollow_check(self) -> None:
        self.write(PROJECTS[JS])
        self.write({"scripts/check": "#!/bin/sh\n# eslint, tsc, vitest\necho ok\n"})
        code, text = self.prove()
        self.assertEqual(code, 1)
        self.assertEqual(text.count("NOT STOPPED"), 13)
        self.assertIn("Nothing is checked: ", text)
        self.assertIn("a comment is no check", text)

    def test_a_check_that_fails_without_a_mistake(self) -> None:
        self.write(PROJECTS[JS])
        self.write({"scripts/check": "#!/bin/sh\necho the reason\nexit 1\n"})
        code, text = self.prove()
        self.assertEqual(code, 1)
        self.assertIn("the reason\nFAILED: `./scripts/check --full` fails", text)
        self.assertNotIn("stopped", text)

    def test_without_a_check_it_could_not_run(self) -> None:
        self.write(PROJECTS[JS])
        code, text = self.prove()
        self.assertEqual(code, 2)
        self.assertIn("`pipeline.py setup` writes one", text)

    def test_what_only_the_full_check_stops(self) -> None:
        self.write(PROJECTS[JS])
        self.write({"scripts/check": sign_check(SIGNS[JS], full=("types",))})
        code, text = self.prove()
        self.assertEqual(code, 0, text)
        self.assertEqual(text.count("only with --full"), 1)
        self.assertIn("stopped      types for JavaScript/TypeScript, only with", text)

    def test_what_the_user_does_not_want(self) -> None:
        self.write(PROJECTS[JS])
        less = {k: v for k, v in SIGNS[JS].items() if k not in ("types", "format")}
        self.write({"scripts/check": sign_check(less)})
        no = "Not wanted: format for JavaScript/TypeScript, types for {}\n"
        for language, code in (("JavaScript/TypeScript", 0), ("Python", 1)):
            with self.subTest(language=language):
                self.write({"ENVIRONMENT.md": no.format(language)})
                self.assertEqual(self.prove()[0], code)
        self.write({"ENVIRONMENT.md": no.format(JS) + "\nNot wanted: tests for Go\n"})
        self.assertIn("stopped      tests (src/canary.test.ts)", self.prove()[1])
        # A no to the strict types is none to the types.
        self.write({"ENVIRONMENT.md": no.format(JS).replace("types", "strict types")})
        code, text = self.prove()
        self.assertEqual(code, 1)
        self.assertIn("not wanted   strict types for", text)
        self.assertIn("NOT STOPPED  types for", text)

    def test_each_kind_of_test_file_gets_a_failing_test(self) -> None:
        more = ("e2e/buy.spec.ts", "tests/api/a.test.ts", "tests/ui/a.test.ts")
        self.write(PROJECTS[JS] | dict.fromkeys(more, 'test("buy", () => {});\n'))
        self.write({"scripts/check": sign_check(SIGNS[JS])})
        code, text = self.prove()
        self.assertEqual(code, 0, text)
        for folder in ("src", "tests/api", "tests/ui"):
            self.assertIn(f"tests ({folder}/canary.test.ts)", text)
        self.assertIn("tests (e2e/canary.spec.ts)", text)
        # Its command for the tests leaves out the ones for the browser.
        check = sign_check(SIGNS[JS]).replace(
            "grep -rnF --exclude-dir=scripts --exclude-dir=.git -- 'throw new",
            "grep -rnF --exclude-dir=scripts --exclude-dir=e2e -- 'throw new",
        )
        self.write({"scripts/check": check})
        code, text = self.prove()
        self.assertEqual(code, 1)
        self.assertIn("NOT STOPPED  tests (e2e/canary.spec.ts)", text)
        self.assertIn("does not run a new e2e/canary.spec.ts", text)

    def test_a_project_without_tests(self) -> None:
        self.write(PROJECTS[JS] | {"scripts/check": sign_check(SIGNS[JS])})
        (self.root / "src/shop.test.ts").unlink()
        code, text = self.prove()
        self.assertEqual(code, 1)
        self.assertIn("- tests: there is none: write a first test", text)
        self.write({"ENVIRONMENT.md": "Not wanted: tests\n"})
        self.assertEqual(self.prove()[0], 0)

    def test_a_language_without_known_mistakes(self) -> None:
        self.write({"app.rb": "puts 1\n", "scripts/check": "#!/bin/sh\nexit 0\n"})
        code, text = self.prove()
        # Nothing is proven then, and the contract must not take this as a proof.
        self.assertEqual(code, 1)
        self.assertIn("not judged   Ruby", text)
        self.assertIn("NOT PROVEN: this knows no mistakes for the languages here", text)
        self.assertNotIn("OK", text)

    def test_the_folder_of_the_real_sources(self) -> None:
        many = {f"examples/{n}.ts": "export const one = 1;\n" for n in range(5)}
        many |= {f"src/api/{n}.gen.ts": "export const one = 1;\n" for n in range(5)}
        many |= {f"scripts/{n}.ts": "export const one = 1;\n" for n in range(5)}
        made = "// Code generated by a tool. DO NOT EDIT.\nexport const one = 1;\n"
        many |= {f"client/{n}.ts": made for n in range(5)}
        many |= {"a.config.ts": "export default {};\n"}
        many |= {"examples/a.test.ts": PROJECTS[JS]["src/shop.test.ts"]}
        self.write(PROJECTS[JS] | many)
        # The project checks only its own sources.
        check = sign_check(SIGNS[JS], where="src/*.ts")
        self.write({"scripts/check": check})
        code, text = self.prove()
        self.assertEqual(code, 0, text)
        self.assertNotIn("but not in", text)

    def test_a_folder_that_the_project_leaves_out(self) -> None:
        more = {f"legacy/{n}.ts": "export const one = 1;\n" for n in range(5)}
        more |= {"server/index.ts": "export const one = 1;\n"}
        self.write(PROJECTS[JS] | more)
        # The check leaves out server/, which has the fewest files.
        check = sign_check(SIGNS[JS], where="src legacy")
        self.write({"scripts/check": check})
        code, text = self.prove()
        self.assertEqual(code, 1, text)
        for kind in ("types", "linter", "commands built from input"):
            self.assertIn(f"NOT STOPPED  {kind} for {JS} in server\n", text)
        self.assertNotIn(" in src", text)
        self.assertNotIn(" in legacy", text)
        self.assertIn("the check leaves out server, for example in a tsconfig", text)
        # The user can leave out that folder alone, and not the others.
        kinds = [k for k in SIGNS[JS] if "tests" not in k]
        no = ", ".join(f"{kind} for {JS} in server" for kind in kinds)
        self.write({"ENVIRONMENT.md": f"Not wanted: {no}\n"})
        code, text = self.prove()
        self.assertEqual(code, 0, text)
        self.write({"scripts/check": sign_check(SIGNS[JS], where="src")})
        code, text = self.prove()
        self.assertEqual(code, 1, text)
        self.assertIn(f"NOT STOPPED  types for {JS} in legacy\n", text)

    def test_a_search_for_unused_files_is_no_other_check(self) -> None:
        self.write(PROJECTS[JS])
        unused = 'find . -name "canary.ts" | grep . && exit 1\nexit 0\n'
        for signs, code in ((SIGNS[JS], 0), ({"tests": SIGNS[JS]["tests"]}, 1)):
            with self.subTest(signs=signs):
                check = sign_check(signs).replace("exit 0\n", unused)
                self.write({"scripts/check": check})
                got, text = self.prove()
                self.assertEqual(got, code, text)
                self.assertNotIn("NOT STOPPED  tests", text)

    def test_the_new_file_has_the_style_of_the_project(self) -> None:
        own = "export function one() {\n\treturn 1\n}\nexport const two = one()\n"
        self.write(PROJECTS[JS] | {"src/shop.ts": own, "src/shop.test.ts": own})
        # Its formatter wants tabs and no semicolons.
        style = "grep -rnE --exclude-dir=scripts '^ |;$' . && exit 1\nexit 0\n"
        signs = {k: text.removesuffix(";") for k, text in SIGNS[JS].items()}
        self.write({"scripts/check": sign_check(signs).replace("exit 0\n", style)})
        planted = pipeline._planted(self.root, Path("src/canary.ts"), JS)  # type: ignore
        texts = "".join(text for text, *_ in planted.values())
        self.assertNotRegex(texts, r"(?m)^ |;$")
        self.assertIn("\n\tcanary.toFixed()\n", texts)
        self.assertEqual(self.prove()[0], 0)

    def test_javascript_without_types_and_modules(self) -> None:
        old = 'const fs = require("node:fs");\nmodule.exports = { fs };\n'
        self.write({"package.json": "{}", "lib/shop.js": old, "lib/more.js": old})
        planted = pipeline._planted(self.root, Path("lib/canary.js"), JS)  # type: ignore
        self.assertIn("/** @type {string} */\nconst canary = 1;", planted["types"][0])
        self.assertIn("exports.canary = canary;\n", planted["-"][0])
        shell = planted["commands built from input"][0]
        self.assertIn('const { execSync } = require("node:child_process");\n', shell)
        self.assertNotIn("export ", "".join(text for text, *_ in planted.values()))

    def test_planted_python_is_valid(self) -> None:
        self.write(PROJECTS[PYTHON])
        planted = pipeline._planted(self.root, Path("src/shop/canary.py"), PYTHON)  # type: ignore
        for kind, (text, *_) in planted.items():
            with self.subTest(kind=kind):
                compile(text, "canary.py", "exec")

    def test_a_check_that_hangs(self) -> None:
        self.write(PROJECTS[JS])
        mark = self.temp / "mark"
        # What it starts does not even end with SIGTERM.
        hang = f"#!/bin/sh\n(trap '' TERM; sleep 1; echo late > '{mark}') &\nwait\n"
        self.write({"scripts/check": hang})
        begin = time.monotonic()
        with mock.patch.object(pipeline, "LIMIT", 0.3):
            code, text = self.prove()
        self.assertEqual(code, 1)
        self.assertIn("It did not end within 0.3 seconds", text)
        time.sleep(max(0, begin + 1.3 - time.monotonic()))
        self.assertFalse(mark.exists())  # what it started was stopped too

    def test_a_check_that_fails_also_without_the_mistake(self) -> None:
        self.write(PROJECTS[JS])
        # Such as a coverage floor, which a new file without tests lowers: it says
        # nothing about the mistake. Times, counts, ranges of lines and names of
        # temporary files differ from run to run.
        check = '#!/bin/sh\ncd "$(dirname "$0")/.."\n'
        check += 'echo "took $(date +%N) ms in $(mktemp -u)"\n'
        check += "found=$(find src -name 'canary*')\n"
        check += '[ -z "$found" ] && exit 0\n'
        check += 'for f in $found; do n=$(wc -l < "$f"); r=1-$n; [ $n = 1 ] && r=1\n'
        check += 'echo "$f $n $n 0% $r, 1->$n"; done\n'
        self.write({"scripts/check": check + "echo 'coverage below 100%'\nexit 1\n"})
        code, text = self.prove()
        self.assertEqual(code, 1, text)
        # It names the file with and without the mistake, so no tool looked at it; the
        # line without the mistake says why.
        self.assertIn(
            f"NOT PROVEN   types for {JS}: src/canary.ts fails without the mistake too: "
            "src/canary.ts\n",
            text,
        )
        self.assertIn(f"NOT PROVEN   linter for {JS}", text)
        self.assertIn(
            f"NOT PROVEN   format for {JS}: src/canary.ts fails without the mistake too",
            text,
        )
        self.assertIn("a coverage floor, a search for unused files, or a rule", text)
        self.assertEqual(text.count("stopped      "), 1)  # the failing test

    def test_a_check_that_fails_also_without_naming_the_file(self) -> None:
        self.write(PROJECTS[JS])
        check = '#!/bin/sh\ncd "$(dirname "$0")/.."\necho "in $(mktemp -u)"\n'
        check += (
            "find src -name 'canary*' | grep -q . && echo 'coverage 50%' && exit 1\n"
        )
        self.write({"scripts/check": check + "exit 0\n"})
        code, text = self.prove()
        self.assertEqual(code, 1, text)
        self.assertIn(
            f"NOT PROVEN   types for {JS}: src/canary.ts fails without the mistake too",
            text,
        )

    def test_a_check_of_the_files_that_git_knows(self) -> None:
        self.write(PROJECTS[JS])
        # Such as pre-commit, which looks only at files in the index.
        check = (
            sign_check(SIGNS[JS])
            .replace(
                "grep -rnF --exclude-dir=scripts --exclude-dir=.git -- ",
                "git ls-files -z -- . ':!scripts' | xargs -0 grep -nF -- ",
            )
            .replace("' .", "'")
        )
        self.write({"scripts/check": check})
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        before = self.git("status", "--porcelain")
        code, text = self.prove()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.git("status", "--porcelain"), before)

    def test_the_containers_of_the_copy_are_its_own(self) -> None:
        log = self.temp / "docker.log"
        bin_folder = self.temp / "bin"
        # A docker that knows one object of each kind of the copy's project.
        fake = f'#!/bin/sh\necho "$*" >> {log}\n'
        fake += (
            'case "$*" in *" ls "*project=prime-pipeline-*) echo "$1-1 $1-2";; esac\n'
        )
        fake += 'case "$*" in "volume rm"*) exit 1;; esac\n'
        self.write({"docker": fake}, bin_folder)
        compose = "services: {}\nvolumes:\n  data:\n    name: shop-data\n"
        self.write(PROJECTS[JS] | {"deploy/dev/compose.yaml": compose})  # also deep
        name = '[ -n "$COMPOSE_PROJECT_NAME" ] && [ "$COMPOSE_PROJECT_NAME" != shop ]'
        name += ' && [ "$POETRY_VIRTUALENVS_IN_PROJECT" = true ]'
        check = sign_check(SIGNS[JS]).replace("exit 0\n", f"{name} || exit 1\nexit 0\n")
        self.write({"scripts/check": check})
        path = f"{bin_folder}{os.pathsep}{os.environ['PATH']}"
        with mock.patch.dict(os.environ, {"PATH": path}):
            code, text = self.prove()
        self.assertEqual(code, 0, text)
        lines = log.read_text().splitlines()
        # Only what has the label of the copy's project, never by the names of the
        # compose file, which can name a volume of the project itself.
        self.assertFalse([line for line in lines if line.startswith("compose")])
        project = lines[0].rpartition("project=")[2]
        self.assertTrue(project.startswith("prime-pipeline-"))
        label = f"--quiet --filter label=com.docker.compose.project={project}"
        self.assertEqual(
            lines,
            [
                f"container ls --all {label}",
                "container rm --force --volumes container-1 container-2",
                f"network ls {label}",
                "network rm network-1 network-2",
                f"volume ls {label}",
                "volume rm --force volume-1 volume-2",
                f"image ls {label}",
                "image rm --force image-1 image-2",
            ],
        )
        self.assertIn(
            "note: remove what the check started yourself: volume volume-1", text
        )

    def test_a_copy_that_stays_is_named(self) -> None:
        self.write(PROJECTS[JS] | {"scripts/check": sign_check(SIGNS[JS])})
        with mock.patch.object(pipeline.shutil, "rmtree"):
            code, text = self.prove()
        self.assertEqual(code, 0, text)
        copy = re.search(r"note: the copy in (\S+) is still there", text)
        self.assertIsNotNone(copy, text)
        shutil.rmtree(copy[1], ignore_errors=True)  # type: ignore[index]

    def trial(self) -> subprocess.Popen[bytes]:
        """A trial in a process of its own, whose check runs until it is stopped."""
        started = self.temp / "started"
        started.unlink(missing_ok=True)
        check = f"#!/bin/sh\necho > {started}\n"  # it also ends with this test
        check += f"while [ -d {self.temp} ]; do sleep 0.1; done\n"
        many = {f"data/{n % 30}/{n}.txt": "x\n" for n in range(3000)}
        self.write(PROJECTS[JS] | many | {"scripts/check": check})
        self.trials.mkdir(exist_ok=True)
        process = subprocess.Popen(
            [sys.executable, "-B", pipeline.__file__, "prove"],
            cwd=self.root,
            env={**os.environ, "TMPDIR": str(self.trials)},
            stdout=subprocess.DEVNULL,
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.default_int_handler),
        )
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        until = time.monotonic() + 60
        while not started.exists():
            self.assertLess(time.monotonic(), until)
            time.sleep(0.01)
        return process

    def test_another_stop_does_not_interrupt_the_cleanup(self) -> None:
        for name, code in ((signal.SIGTERM, 143), (signal.SIGINT, 130)):
            with self.subTest(signal=name):
                process = self.trial()
                self.assertEqual(len(list(self.trials.iterdir())), 1)
                while process.poll() is None and any(self.trials.iterdir()):
                    process.send_signal(name)
                    time.sleep(0.01)
                self.assertEqual(process.wait(15), code)
                self.assertEqual(list(self.trials.iterdir()), [])

    def test_a_stop_does_not_interrupt_the_last_cleanup(self) -> None:
        self.write(PROJECTS[JS] | {"scripts/check": sign_check(SIGNS[JS])})
        remove = shutil.rmtree
        for name in (signal.SIGTERM, signal.SIGINT):

            def stopped(*args: object, **options: object) -> None:
                signal.raise_signal(name)
                remove(*args, **options)  # type: ignore[arg-type]

            with (
                self.subTest(signal=name),
                mock.patch.object(pipeline.shutil, "rmtree", stopped),
            ):
                code, text = self.prove()
                self.assertEqual(code, 0, text)
                self.assertEqual(list(self.trials.iterdir()), [])

    def test_a_kill_during_the_cleanup_leaves_the_copy_to_the_next_trial(self) -> None:
        self.write(PROJECTS[JS] | {"scripts/check": sign_check(SIGNS[JS])})
        remove = shutil.rmtree

        def killed(path: Path, **_: object) -> None:
            for name in os.listdir(path):  # what lies at the top goes first
                if os.path.isfile(os.path.join(path, name)):
                    os.unlink(os.path.join(path, name))
            raise SystemExit

        with mock.patch.object(pipeline.shutil, "rmtree", killed):
            with self.assertRaises(SystemExit):
                self.prove()
        (left,) = self.trials.iterdir()
        self.assertTrue((left / "shop/src").is_dir())
        self.assertIs(shutil.rmtree, remove)
        text = self.prove()[1]
        self.assertIn(f"removed {left}, the copy of a trial that was killed", text)
        self.assertEqual(list(self.trials.iterdir()), [])

    def test_what_a_killed_trial_left_goes_but_no_volume_of_the_project(self) -> None:
        left = self.trials / "prime-pipeline-killed"
        modules = left / "shop/.go/pkg/mod/x@v1"
        self.write({"compose.yaml": "services: {}\n"}, left / "shop")
        self.write({"x.go": "package x\n"}, modules)
        modules.chmod(0o555)
        (left / pipeline.RUNNING).touch()
        log, bin_folder = self.temp / "docker.log", self.temp / "bin"
        fake = f'#!/bin/sh\necho "$*" >> {log}\n'
        fake += 'case "$*" in "volume ls "*-killed) echo "shop-data ${5##*=}_data";;\n'
        fake += '*" ls "*-killed) echo "$1-1";; esac\n'
        self.write({"docker": fake}, bin_folder)
        self.write(PROJECTS[JS] | {"scripts/check": sign_check(SIGNS[JS])})
        path = f"{bin_folder}{os.pathsep}{os.environ['PATH']}"
        with mock.patch.dict(os.environ, {"PATH": path}):
            code, text = self.prove()
        self.assertEqual(code, 0, text)
        self.assertEqual(
            [line for line in log.read_text().splitlines() if " rm " in line],
            [
                "container rm --force --volumes container-1",
                "network rm network-1",
                "volume rm --force prime-pipeline-killed_data",
                "image rm --force image-1",
            ],
        )
        self.assertIn("made the Docker volume shop-data. It stays", text)
        self.assertEqual(list(self.trials.iterdir()), [])

    def test_a_docker_without_an_answer_does_not_hold_the_end(self) -> None:
        bin_folder = self.temp / "bin"
        files = PROJECTS[JS] | {"compose.yaml": "services: {}\n"}
        self.write(files | {"scripts/check": sign_check(SIGNS[JS])})
        path = f"{bin_folder}{os.pathsep}{os.environ['PATH']}"
        said = "note: Docker did not answer, so containers of a trial can be left"
        for docker, killed, times in (
            ("exec sleep 60", False, 1),
            ("exit 1", False, 0),  # it does not run, and the check did not need it
            ("exit 1", True, 1),
        ):
            with (
                self.subTest(docker=docker, killed=killed),
                mock.patch.dict(os.environ, {"PATH": path}),
                mock.patch.object(pipeline, "DOCKER_LIMIT", 0.3),
            ):
                self.write({"docker": f"#!/bin/sh\n{docker}\n"}, bin_folder)
                if killed:
                    left = self.trials / "prime-pipeline-killed"
                    self.write({"shop/compose.yaml": "", pipeline.RUNNING: ""}, left)
                code, text = self.prove()
                self.assertEqual(code, 0, text)
                self.assertEqual(text.count(said), times, text)
                self.assertEqual(list(self.trials.iterdir()), [])

    def test_a_copy_with_a_mounted_folder_stays_until_it_is_unmounted(self) -> None:
        self.write(PROJECTS[JS] | {"scripts/check": sign_check(SIGNS[JS])})
        left = self.trials / "prime-pipeline-killed"
        self.write({"shop/mnt/data.txt": "mine\n", pipeline.RUNNING: ""}, left)
        mounts = self.temp / "mountinfo"
        mounts.write_text(f"36 25 0:31 / {left}/shop/mnt rw - tmpfs none rw\n")
        with mock.patch.object(pipeline, "MOUNTS", mounts):
            code, text = self.prove()
            self.assertEqual(code, 0, text)
            self.assertIn("because a check mounted something in it", text)
            self.assertTrue((left / "shop/mnt/data.txt").exists())
            mounts.write_text("")
            self.assertIn(f"removed {left}", self.prove()[1])
        self.assertEqual(list(self.trials.iterdir()), [])

    def test_a_copy_that_is_gone_before_the_end_changes_no_result(self) -> None:
        self.write(PROJECTS[JS] | {"scripts/check": sign_check(SIGNS[JS])})

        def gone(copy: Path, *_: object, **__: object) -> None:
            shutil.rmtree(copy.parent)

        with mock.patch.object(pipeline, "_remove_containers", gone):
            code, text = self.prove()
        self.assertEqual(code, 0, text)

    def test_the_next_trial_removes_the_copy_of_a_killed_one(self) -> None:
        killed = self.trial()
        (left,) = self.trials.iterdir()
        running = self.trial()
        (other,) = set(self.trials.iterdir()) - {left}
        killed.kill()
        killed.wait()
        unknown = self.trials / "prime-pipeline-of-an-older-version"
        unknown.mkdir()
        self.write({"scripts/check": sign_check(SIGNS[JS])})
        code, text = self.prove()
        self.assertEqual(code, 0, text)
        self.assertIn(f"removed {left}, the copy of a trial that was killed", text)
        self.assertEqual(set(self.trials.iterdir()), {other, unknown})
        self.assertIsNone(running.poll())

    def test_nothing_in_the_copy_leads_back(self) -> None:
        root, outside = self.root, self.temp / "outside.txt"
        outside.write_text("out\n")
        (self.temp / "back").symlink_to(root / "data/list.txt")
        os.mkfifo(root / "pipe")
        self.write(PROJECTS[JS])
        bins = {".venv/bin/tool": f"#!{root}/.venv/bin/python\n"}
        # An editable install, the path of a package and of a database.
        site = ".venv/lib/python3/site-packages"
        bins[f"{site}/__editable___shop_finder.py"] = (
            f"MAPPING = {{'shop': '{root}/shop'}}\n"
        )
        bins[f"{site}/shop.pth"] = f"{root}/src\n"
        bins[".env"] = f"DB={root}/dev.db\n"
        self.write(bins | {"data/list.txt": "one\n", "data/sub/x": "x\n"})
        for name, goal in (
            ("inside", "data/list.txt"),
            ("absolute", root / "data/list.txt"),
            ("folder", root / "data"),
            ("around", f"../{root.name}/data/list.txt"),
            ("other", "../outside.txt"),
            ("back", "../back"),
            ("broken", root / "nowhere"),
        ):
            (root / name).symlink_to(goal)
        write = "for f in inside absolute folder/list.txt around back; do "
        write += "[ -e $f ] && echo two >> $f || exit 1; done; [ -L inside ] || exit 1"
        check = sign_check(SIGNS[JS]).replace(
            "exit 0\n", f"cat other || exit 1; {write}\n"
        )
        check += 'case "$(cat .venv/bin/tool)" in "#!$PWD"/*) ;; *) exit 1;; esac\n'
        check += f'grep -qF "$PWD/shop" {site}/__editable___shop_finder.py || exit 1\n'
        check += f'grep -qx "$PWD/src" {site}/shop.pth || exit 1\n'
        check += 'grep -qx "DB=$PWD/dev.db" .env || exit 1\n'
        self.write({"scripts/check": check})
        before = state(root)
        code, text = self.prove()
        self.assertEqual(code, 0, text)
        self.assertEqual(state(root), before)
        self.assertEqual(outside.read_text(), "out\n")

    def test_git_works_in_the_copy_without_its_objects(self) -> None:
        self.write(PROJECTS[JS] | {".gitignore": "node_modules/\n"})
        # The tools are in an ignored folder, and the check asks Git.
        use = "node_modules/tool && git log -1 --format=%s | grep -qx base || exit 1\n"
        use += "git add -A && git commit -qm more || exit 1\n"
        use += "[ -z \"$(find .git/objects -name '*.pack' -size +0)\" ] || exit 1\n"
        use += '[ "$(git rev-parse --show-toplevel)" = "$PWD" ] || exit 1\n'
        use += '[ "$(git config core.fsmonitor)" = false ] || exit 1\n'
        own = "export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid\n"
        own += "export GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid\n"
        check = sign_check(SIGNS[JS]).replace("exit 0\n", "echo > new\n" + own + use)
        self.write({"scripts/check": check})
        self.git("init", "-qb", "main")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        self.git("gc", "-q")
        linked = self.temp / "linked"
        self.git("worktree", "add", "-q", str(linked), "-b", "other")
        branch = '#!/bin/sh\n[ "$(git branch --show-current)" = {} ]\n'
        self.write({"node_modules/tool": branch.format("main")})
        self.write({"node_modules/tool": branch.format("other")}, linked)
        for root in (self.root, linked):
            with self.subTest(root=root.name):
                before = state(self.root), state(linked)
                # As in a hook, where Git says which repository it means.
                own = {"GIT_DIR": str(self.root / ".git")}
                with mock.patch.dict(os.environ, own):
                    code, text = self.prove(root=root)
                self.assertEqual(code, 0, text)
                self.assertEqual((state(self.root), state(linked)), before)
        self.git("config", "core.worktree", str(self.root))  # as in a submodule
        self.assertEqual(self.prove()[0], 0)

    def test_it_works_in_a_submodule(self) -> None:
        part, place = self.temp / "part", self.root / "part \u00fc"
        top = 'cd "$(dirname "$0")/.."\n[ "$(git rev-parse --show-toplevel)" = "$PWD" ]'
        check = f"#!/bin/sh\n{top} || exit 1\n" + sign_check({})
        self.write({"README.md": "# Part\n", "scripts/check": check}, part)
        self.git("init", "-q", root=part)
        self.git("add", "-A", root=part)
        self.git("commit", "-qm", "base", root=part)
        self.git("init", "-q")
        local = ("-c", "protocol.file.allow=always")
        self.git(*local, "submodule", "--quiet", "add", str(part), place.name)
        # Git names the folder of a submodule in its settings, from where they are. A
        # sparse checkout moves that into a second file.
        for sparse in (False, True):
            with self.subTest(sparse=sparse):
                if sparse:
                    self.git("sparse-checkout", "set", "scripts", root=place)
                before = state(self.root)
                code, text = self.prove(root=place)
                self.assertEqual(code, 0, text)
                self.assertIn("stops 2 of 2 mistakes", text)
                self.assertEqual(state(self.root), before)

    def test_prove_new_languages_each_mistake_is_stopped(self) -> None:
        for language, files in OTHER_PROJECTS.items():
            with self.subTest(language=language):
                root = self.temp / language.strip(".")
                signs = OTHER_SIGNS[language]
                self.write(files | {"scripts/check": sign_check(signs)}, root)
                before = state(root)
                code, text = self.prove(root=root)
                self.assertEqual(code, 0, text)
                for kind in signs:
                    name = "tests (" if kind == "tests" else f"{kind} for {language}"
                    self.assertIn(f"stopped      {name}", text)
                for kind in TEXT_SIGNS:
                    self.assertIn(f"stopped      {kind}\n", text)
                count = len(signs) + len(TEXT_SIGNS)
                self.assertIn(f"stops {count} of {count} mistakes", text)
                self.assertNotIn("not judged", text)
                self.assertEqual(state(root), before)

    def test_prove_new_languages_planted_files(self) -> None:
        root = self.temp / "dotnet"
        self.write(OTHER_PROJECTS[".NET"], root)
        files = [Path(name) for name in OTHER_PROJECTS[".NET"]]
        place = Path("src/Shop/canary.cs")
        planted = pipeline._planted(root, place, ".NET")  # type: ignore
        self.assertTrue(planted["-"][0].startswith("namespace Shop;\n\npublic static"))
        tests = pipeline._failing_tests(root, files, ".NET")  # type: ignore
        self.assertEqual([str(m.file) for m in tests], ["tests/Shop.Tests/canary.cs"])
        self.assertIn(
            "namespace Shop.Tests;\n\npublic class CanaryTests", tests[0].text
        )
        self.assertIn("[Xunit.Fact]", tests[0].text)
        # The framework of the tests beside, and namespaces in braces.
        old = (
            "namespace Shop.Tests\n{\n    public class A\n    {\n        [TestMethod]\n"
        )
        self.write({"tests/Shop.Tests/UnitTest1.cs": old + "    }\n}\n"}, root)
        text = pipeline._failing_tests(root, files, ".NET")[0].text  # type: ignore
        self.assertIn(
            "\n    [Microsoft.VisualStudio.TestTools.UnitTesting.TestClass]", text
        )
        self.assertTrue(text.startswith("namespace Shop.Tests\n{\n"))
        blood = self.temp / "blood"
        self.write(OTHER_PROJECTS["Blood"], blood)
        names = [Path(name) for name in OTHER_PROJECTS["Blood"]]
        test = pipeline._failing_tests(blood, names, "Blood")[0]  # type: ignore
        self.assertEqual(str(test.file), "src/canary_tests.blood")
        self.assertTrue(test.text.startswith('namespace shop\n\ntest "canary" {\n'))
        docker = self.temp / "docker"
        self.write({"deploy/Dockerfile": "FROM alpine\n"}, docker)
        places = pipeline._places(docker, [Path("deploy/Dockerfile")], "Dockerfile")  # type: ignore
        self.assertEqual([str(p) for p in places], ["deploy/canary.Dockerfile"])

    def test_prove_new_languages_name_what_gets_through(self) -> None:
        hints = {
            ("PowerShell", "swallowed errors"): "needs -EnableExit",
            ("Bicep", "linter"): '"no-unused-vars": {"level": "error"}',
            ("Dockerfile", "linter"): "hadolint for each Dockerfile",
            ("Shell", "linter"): "shellcheck for each *.sh file",
            (".NET", "linter"): "`dotnet build --no-incremental -warnaserror`",
            (
                ".NET",
                "format",
            ): "`dotnet format whitespace --folder --verify-no-changes`",
            ("Blood", "linter"): "`blood lint`",
        }
        for language, signs in OTHER_SIGNS.items():
            root = self.temp / language.strip(".")
            self.write(OTHER_PROJECTS[language], root)
            for kind in signs:
                with self.subTest(language=language, kind=kind):
                    less = {k: text for k, text in signs.items() if k != kind}
                    self.write({"scripts/check": sign_check(less)}, root)
                    code, text = self.prove(root=root)
                    self.assertEqual(code, 1, text)
                    self.assertEqual(text.count("NOT "), 1, text)
                    name = "tests" if kind == "tests" else f"{kind} for {language}"
                    self.assertIn(f"NOT STOPPED  {name}", text)
                    self.assertIn(hints.get((language, kind), f"- {name}"), text)
        # The mistakes in the text of every project.
        root = self.temp / "Shell"
        for kind, hint in (
            ("whitespace check", "`python3 scripts/check_text.py whitespace`"),
            ("link check", "`python3 scripts/check_text.py links`"),
        ):
            with self.subTest(kind=kind):
                check = sign_check(OTHER_SIGNS["Shell"])
                check = check.replace(TEXT_SIGNS[kind], "in no file")
                self.write({"scripts/check": check}, root)
                code, text = self.prove(root=root)
                self.assertEqual(code, 1, text)
                self.assertIn(f"NOT STOPPED  {kind}\n", text)
                self.assertIn(f"- {kind}: the check needs {hint}", text)
                self.assertIn(f"Not wanted: {kind}\n", text)
                self.write({"ENVIRONMENT.md": f"Not wanted: {kind}\n"}, root)
                self.assertEqual(self.prove(root=root)[0], 0)
                (root / "ENVIRONMENT.md").unlink()

    def test_prove_new_languages_a_secret_only_where_the_check_looks_for_one(
        self,
    ) -> None:
        self.write(OTHER_PROJECTS["Shell"])
        signs = OTHER_SIGNS["Shell"] | {"secret scan": "^ghp_[A-Za-z0-9]{36}$"}
        check = sign_check(signs)
        self.write({"scripts/check": check})
        code, text = self.prove()
        self.assertEqual(code, 0, text)
        self.assertNotIn("secret scan", text)
        # A check that runs a secret scanner of its own gets one, built at run time.
        scanner = ": gitleaks dir\ncd "
        self.write({"scripts/check": check.replace("cd ", scanner, 1)})
        code, text = self.prove()
        self.assertEqual(code, 0, text)
        self.assertIn("stopped      secret scan\n", text)
        check = sign_check(OTHER_SIGNS["Shell"]).replace("cd ", scanner, 1)
        self.write({"scripts/check": check})
        code, text = self.prove()
        self.assertEqual(code, 1, text)
        self.assertIn("NOT STOPPED  secret scan\n", text)
        self.assertIn("scripts/supply_chain.py --worktree", text)
        source = (HERE / "pipeline.py").read_text(encoding="utf-8")
        self.assertNotRegex(source, "ghp_[A-Za-z0-9]{36}")

    def declared_check(self, lines: str) -> None:
        """A Shell project whose check also notices what the lines say."""
        self.write(OTHER_PROJECTS["Shell"])
        check = sign_check(OTHER_SIGNS["Shell"]).replace("exit 0\n", lines + "exit 0\n")
        self.write({"scripts/check": check})

    def test_declared_mistakes_count_only_with_their_own_check(self) -> None:
        self.declared_check(
            "grep -q walk src/run.sh && { echo 'FAILED  tests: sh t.sh'\n"
            # What a test runner prints below the line of the check is no other check.
            "  echo 'FAILED tests/run.bats::walks - assert'; exit 1; }\n"
            "[ -e src/extra.sh ] && { echo 'FAILED  linter: shellcheck'\n"
            "  echo 'FAILED  tests: sh t.sh'; exit 1; }\n"
            "grep -q quiet src/lib.sh && exit 1\n"
        )
        mistakes = [
            {"name": "walks", "check": "tests", "file": "src/run.sh"}
            | {"replace": "echo run", "with": "echo walk"},
            {"name": "extra", "check": "linter", "file": "src/extra.sh"}
            | {"text": "#!/bin/sh\necho extra\n"},
            {"name": "unseen", "check": "tests", "file": "src/lib.sh"}
            | {"replace": "lib", "with": "LIB"},
            {"name": "quiet", "check": "tests", "file": "src/lib.sh"}
            | {"replace": "lib", "with": "quiet"},
        ]
        self.write({".prime/agent/mistakes.json": json.dumps({"mistakes": mistakes})})
        before = state(self.root)
        code, text = self.prove()
        self.assertEqual(code, 1, text)
        self.assertIn("stopped      walks (declared)\n", text)
        self.assertIn("NOT STOPPED  extra: failed: linter, tests\n", text)
        self.assertIn("NOT STOPPED  unseen: failed: none\n", text)
        self.assertIn(
            'NOT PROVEN   quiet: no line names the check that failed: set "fail', text
        )
        self.assertIn("- extra (declared): only the check linter has to fail", text)
        self.assertIn("FAILED: 3 of 7 mistakes got through", text)
        self.assertIn("Correct that and repeat this.\n", text)
        self.assertNotIn("Not wanted", text)
        self.assertNotIn("no product bug", text)
        self.assertEqual(state(self.root), before)
        # Another check command names its failed checks in its own way.
        self.declared_check(
            "grep -q walk src/run.sh && { echo '[tests] failed'; exit 1; }\n"
        )
        data = {"failed_line": "^\\[{check}\\] failed$", "mistakes": mistakes[:1]}
        self.write({".prime/agent/mistakes.json": json.dumps(data)})
        code, text = self.prove()
        self.assertEqual(code, 0, text)
        self.assertIn("stopped      walks (declared)\n", text)
        self.assertIn("stops 4 of 4 mistakes", text)

    def test_declared_mistakes_or_none(self) -> None:
        self.declared_check("")
        code, text = self.prove()
        self.assertEqual(code, 0, text)
        self.assertIn(
            "no product bug was planted: .prime/agent/mistakes.json can", text
        )
        # They prove a check of a language that this does not know.
        self.root = self.temp / "ruby"
        check = sign_check({}).replace(
            "exit 0\n", "grep -q 2 app.rb && { echo 'FAILED  tests: rspec'; exit 1; }\n"
        )
        self.write({"app.rb": "puts 1\n", "scripts/check": check + "exit 0\n"})
        code, text = self.prove()
        self.assertEqual(code, 1, text)
        self.assertIn("NOT PROVEN: this knows no mistakes for the languages here", text)
        bug = {"name": "two", "check": "tests", "file": "app.rb"}
        bug |= {"replace": "1", "with": "2"}
        self.write({".prime/agent/mistakes.json": json.dumps({"mistakes": [bug]})})
        code, text = self.prove()
        self.assertEqual(code, 0, text)
        self.assertIn("not judged   Ruby: no mistakes are known for it here; ", text)
        self.assertIn("stopped      two (declared)", text)

    def test_declared_mistakes_that_cannot_be_planted(self) -> None:
        self.declared_check("")
        (self.root / "out").symlink_to(self.temp)
        good = {"name": "a", "check": "tests"}
        for data, said in (
            ("{", "is no JSON"),
            ({"mistakes": []}, 'needs "mistakes", a list'),
            (
                {"mistakes": [{"name": "a"}]},
                "mistake 1 in .prime/agent/mistakes.json needs",
            ),
            (
                {"mistakes": [good | {"file": "../x", "text": "x"}]},
                "../x of mistake 1: no file",
            ),
            (
                {"mistakes": [good | {"file": "/tmp/x", "text": "x"}]},
                "no file of the project",
            ),
            (
                {"mistakes": [good | {"file": "out/x", "text": "x"}]},
                "no file of the project",
            ),
            (
                {"mistakes": [good | {"file": "src/run.sh", "text": "x"}]},
                'use "replace"',
            ),
            (
                {
                    "mistakes": [
                        good | {"file": "src/run.sh", "replace": "h", "with": "x"}
                    ]
                },
                "has to be in src/run.sh exactly once",
            ),
            (
                {
                    "mistakes": [
                        good | {"file": "src/run.sh", "replace": "no", "with": "x"}
                    ]
                },
                "exactly once",
            ),
            (
                {
                    "failed_line": "^FAILED",
                    "mistakes": [good | {"file": "a", "text": "x"}],
                },
                '"failed_line" in .prime/agent/mistakes.json',
            ),
        ):
            with self.subTest(said=said):
                text = data if isinstance(data, str) else json.dumps(data)
                self.write({".prime/agent/mistakes.json": text})
                code, output = self.prove()
                self.assertEqual(code, 2, output)
                self.assertIn(said, output)
        self.assertFalse((self.temp / "x").exists())

    def test_one_copy_at_a_time(self) -> None:
        log = self.temp / "runs.log"
        # Each run notes its start and end, and whether the declared mistake is there.
        lines = f'echo "start $(date +%s%N) $PWD" >> {log}\n'
        lines += f"trap 'echo \"end $(date +%s%N)\" >> {log}' EXIT\n"
        lines += f"[ -e src/extra.sh ] && echo declared >> {log}\nsleep 0.05\n"
        lines += "[ -e src/extra.sh ] && { echo 'FAILED  linter: x'; exit 1; }\n"
        self.write(OTHER_PROJECTS["Shell"])
        check = sign_check(OTHER_SIGNS["Shell"]).replace('cd "$(dirname', "CD", 1)
        check = check.replace("CD", lines + 'cd "$(dirname', 1)
        self.write({"scripts/check": check})
        bug = {
            "name": "extra",
            "check": "linter",
            "file": "src/extra.sh",
            "text": "x\n",
        }
        self.write({".prime/agent/mistakes.json": json.dumps({"mistakes": [bug]})})
        code, text = self.prove()
        self.assertEqual(code, 0, text)
        runs, copies, declared = [], set(), 0
        for line in log.read_text().splitlines():
            word, *rest = line.split(" ", 2)
            if word == "start":
                runs.append([int(rest[0]), None])
                copies.add(rest[1])
            elif word == "end":
                runs[-1][1] = int(rest[0])
            else:
                declared += 1
        self.assertEqual(declared, 1)
        self.assertEqual(len(copies), 1)  # one copy for all runs
        self.assertGreater(len(runs), 5)
        for (_, end), (start, _) in zip(runs, runs[1:]):
            self.assertLess(end, start)  # the next one starts after the end

    def test_a_planted_file_does_not_write_through_a_link(self) -> None:
        outside = self.temp / "outside.sh"
        outside.write_text("#!/bin/sh\necho outside\n")
        self.write(OTHER_PROJECTS["Shell"])
        (self.root / "src/canary.sh").symlink_to(outside)
        # The link is there again for each run.
        check = sign_check(OTHER_SIGNS["Shell"]).replace(
            "exit 0\n", "[ -L src/canary.sh ] || exit 1\nexit 0\n"
        )
        self.write({"scripts/check": check})
        code, text = self.prove()
        self.assertEqual(code, 0, text)
        self.assertIn("stopped      linter for Shell", text)
        self.assertEqual(outside.read_text(), "#!/bin/sh\necho outside\n")
        self.assertTrue((self.root / "src/canary.sh").is_symlink())

    def test_remembered_pass_not_in_prove_copies(self) -> None:
        runs = self.temp / "runs"
        rows = '    ("signs", "sh scripts/signs.sh", FAST),\n'
        rows += f'    ("slow", "sh -c \'echo >> {runs}\'", FULL),\n'
        check = pipeline.CHECK.replace("@CHECKS@", rows)
        self.write(OTHER_PROJECTS["Shell"] | {"scripts/check": check})
        self.write({"scripts/signs.sh": sign_check(OTHER_SIGNS["Shell"])})
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        for said in ("", "passed before"):
            done = subprocess.run(
                ["./scripts/check", "--full"],
                cwd=self.root,
                capture_output=True,
                text=True,
            )
            self.assertEqual(done.returncode, 0, done.stdout)
            self.assertIn(said, done.stdout)
        passed = self.root / ".git/prime-agent-check-passed.json"
        before = passed.read_text()
        code, text = self.prove()
        self.assertEqual(code, 0, text)
        # The copy ran its check, the planted mistakes too, and kept no pass.
        self.assertEqual(len(runs.read_text().splitlines()), 2)
        self.assertEqual(passed.read_text(), before)


class RunnerTest(PipelineTest):
    """The scripts/check that setup writes, with small scripts as its tools."""

    def setUp(self) -> None:
        super().setUp()
        tool = "#!/bin/sh\n"
        self.write(
            {
                "node_modules/.bin/good": f"{tool}echo fine\n",
                "node_modules/.bin/bad": f"{tool}printf '\\033[31mred\\033[0m\\n'; exit 3\n",
                "node_modules/.bin/quiet": f"{tool}exit 0\n",
                "app/.venv/bin/where": f'{tool}echo "$CI ${{PWD##*/}} $1"; exit 1\n',
            }
        )

    def check(self, table: str, *args: str) -> tuple[int, str]:
        rows = "".join(f"    ({row}),\n" for row in table.splitlines())
        text = pipeline.CHECK.replace("@CHECKS@", rows).replace("@INSTALL@", "npm ci")
        self.write({"scripts/check": text})
        command = [str(self.root / "scripts/check"), *args]
        done = subprocess.run(
            command, cwd=self.temp, capture_output=True, text=True, check=False
        )
        return done.returncode, done.stdout + done.stderr

    def test_all_pass(self) -> None:
        code, text = self.check('"one", "good", FAST\n"two", "quiet", FAST')
        self.assertEqual((code, text), (0, "ok      one\nok      two\n"))

    def test_one_fails_and_the_others_still_run(self) -> None:
        code, text = self.check('"one", "bad --all", FAST\n"two", "good", FAST')
        self.assertEqual(code, 1)
        self.assertEqual(text, "FAILED  one: bad --all\nred\n\nok      two\n")

    def test_a_missing_tool_is_a_failure(self) -> None:
        code, text = self.check('"one", "nowhere-to-find -x", FAST')
        self.assertEqual(code, 1)
        self.assertIn("nowhere-to-find is not installed. Run `npm ci`", text)

    def test_on_wsl_no_check_runs_the_tools_of_windows(self) -> None:
        found: dict[str, object] = {"__name__": "check", "__file__": "scripts/check"}
        exec(pipeline.CHECK.replace("@CHECKS@", ""), found)  # our own template
        linux = ["/usr/bin", "/mnt/data/bin", "/home/me/.local/bin"]
        windows = [
            "/mnt/c/Windows/system32",
            "/mnt/c/Program Files/PowerShell/7",
            "/mnt/d",
        ]
        os.environ["PATH"] = os.pathsep.join([linux[0], *windows, *linux[1:]])
        for release, kept in (
            ("6.18.58.1-microsoft-standard-WSL2", linux),
            ("6.12.9-arch1-1", [linux[0], *windows, *linux[1:]]),
        ):
            with self.subTest(release=release):
                with mock.patch("platform.release", return_value=release):
                    self.assertEqual(found["own_path"]().split(os.pathsep), kept)
        with (
            mock.patch(
                "platform.release", return_value="5.15.1-microsoft-standard-WSL2"
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            found["main"]([])
        self.assertEqual(os.environ["PATH"], os.pathsep.join(linux))

    def test_a_tool_that_only_prints(self) -> None:
        for output, code in (("", 0), ("shop.go", 1)):
            with self.subTest(output=output):
                fake = f"#!/bin/sh\nprintf '{output}'\n"
                self.write({"node_modules/.bin/gofmt": fake})
                self.assertEqual(self.check('"format", "gofmt -l .", FAST')[0], code)

    def test_a_computer_without_the_program_git(self) -> None:
        tools = self.temp / "tools"
        tools.mkdir()
        (tools / "python3").symlink_to(sys.executable)
        self.write({"a.sh": ""})
        with mock.patch.dict(os.environ, {"PATH": str(tools)}):
            code, text = self.check('"all", "quiet {*.sh}", FAST', "--full")
        self.assertEqual((code, text), (0, "ok      all\n"))

    def test_a_table_without_a_fast_check(self) -> None:
        for table in ("", '"one", "good", FULL'):
            for args in ((), ("--full",)):
                with self.subTest(table=table, args=args):
                    code, text = self.check(table, *args)
                    self.assertEqual(code, 1)
                    self.assertIn("has no fast check: add one", text)

    def test_the_slow_ones_run_only_with_full(self) -> None:
        table = '"end", "bad", LAST\n"slow", "good", FULL\n"one", "good", FAST'
        self.assertEqual(self.check(table), (0, "ok      one\n"))
        code, text = self.check(table, "--full")
        self.assertEqual(code, 1)
        self.assertTrue(text.startswith("ok      one\nok      slow\nFAILED  end"))
        text = self.check(table.replace("good", "bad"), "--full")[1]
        self.assertEqual(text.count("FAILED"), 3)  # a failure does not end it

    def test_another_option_is_an_error(self) -> None:
        code, text = self.check('"one", "good", FAST', "--fast")
        self.assertEqual((code, text), (2, "usage: scripts/check [--full] [--again]\n"))

    def test_a_check_in_a_folder_has_its_tools_and_ci(self) -> None:
        text = self.check('"one", "where \'a b\'", FAST, "app"')[1]
        self.assertIn("\n1 app a b\n", text)

    def test_the_end_of_the_check_stops_its_tools(self) -> None:
        # It runs until it is stopped, also on a busy computer: at most 10 seconds.
        slow = "#!/bin/sh\ntrap 'echo > ../stopped; exit' TERM\necho > ../started\n"
        slow += "i=0\nwhile [ $i -lt 50 ]; do sleep 0.2; i=$((i + 1)); done\n"
        self.write({"node_modules/.bin/slow": slow})
        rows = '    ("one", "slow", FAST),\n'
        self.write({"scripts/check": pipeline.CHECK.replace("@CHECKS@", rows)})
        started, stopped = self.temp / "started", self.temp / "stopped"
        for name, code in (("SIGINT", 130), ("SIGTERM", 143)):
            with self.subTest(signal=name):
                # Also when this test runs where SIGINT is ignored, such as in the
                # background of a shell.
                process = subprocess.Popen(
                    [str(self.root / "scripts/check")],
                    preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
                )
                try:
                    while not started.exists():
                        time.sleep(0.01)
                    process.send_signal(getattr(signal, name))
                    self.assertEqual(process.wait(15), code)
                    for _ in range(100):
                        if stopped.exists():
                            break
                        time.sleep(0.02)
                    self.assertTrue(stopped.exists())
                finally:
                    process.kill()
                    process.wait()
                    stopped.unlink(missing_ok=True)
                    started.unlink(missing_ok=True)

    def test_setup_new_languages_file_lists_without_a_shell(self) -> None:
        self.write({"node_modules/.bin/names": '#!/bin/sh\necho "$*"; exit 1\n'})
        self.write({"a.sh": "", "b.bash": "", "c.sh": "", "gone.sh": "", "d/e.sh": ""})
        self.write({"node_modules/x/install.sh": "", "web/node_modules/y.sh": ""})
        self.write({".gitignore": "node_modules/\nc.sh\n"})
        self.git("init", "-q")
        self.git("add", "a.sh", "gone.sh")
        (self.root / "gone.sh").unlink()  # still in the index
        table = '"all", "names -x {*.sh,*.bash}", FAST\n'
        table += (
            '"some", "names {*.sh,*.bash,!b.*}", FAST\n"none", "names {*.md}", FAST'
        )
        code, text = self.check(table)
        self.assertEqual(code, 1, text)
        # Files that Git knows, also new ones, without ignored ones; no shell read them.
        self.assertIn(
            "FAILED  all: names -x {*.sh,*.bash}\n-x a.sh b.bash d/e.sh\n", text
        )
        self.assertIn("FAILED  some: names {*.sh,*.bash,!b.*}\na.sh d/e.sh\n", text)
        self.assertIn("ok      none: no files for it\n", text)
        # A name can have any bytes.
        (self.root / os.fsdecode(b"gr\xfcn.sh")).write_bytes(b"")
        self.assertIn(" d/e.sh gr", self.check(table)[1])
        (self.root / os.fsdecode(b"gr\xfcn.sh")).unlink()
        # Without Git: the files outside hidden folders and packages.
        shutil.rmtree(self.root / ".git")
        self.assertIn("\n-x a.sh b.bash c.sh d/e.sh\n", self.check(table)[1])

    def counted(self) -> None:
        """Tools `count-<name>` that write their name to a list, in a repository."""
        self.ran = self.temp / "ran"
        for name in ("lint", "test", "build", "ui"):
            fails = f"{self.temp}/{name}-fails"
            tool = f"#!/bin/sh\necho {name} >> {self.ran}\ntest ! -e {fails}\n"
            self.write({f"node_modules/.bin/{name}": tool})
        ignored = "node_modules/\n.env\ndist/\ngenerated/\n"
        self.write({".gitignore": ignored, "a.txt": "a\n"})
        self.git("init", "-q")

    TABLE = (
        '"lint", "lint", FAST\n"test", "test", FAST\n'
        '"build", "build", FULL\n"ui", "ui", LAST'
    )

    def ran_now(self, *args: str, code: int = 0, table: str = "") -> str:
        """The checks that ran, in the order of their names."""
        self.ran.unlink(missing_ok=True)
        found, self.said = self.check(table or self.TABLE, *args)
        self.assertEqual(found, code, self.said)
        ran = self.ran.read_text().split() if self.ran.exists() else []
        return " ".join(sorted(ran))

    def passed_file(self) -> Path:
        return self.root / ".git/prime-agent-check-passed.json"

    def test_a_check_that_passed_does_not_run_again_on_the_same_files(self) -> None:
        self.counted()
        self.assertEqual(self.ran_now(), "lint test")
        self.assertEqual(self.ran_now(), "")
        self.assertRegex(
            self.said,
            r"^passed before for exactly these files at \d{4}-\d\d-\d\d \d\d:\d\d; "
            r"--again repeats it\n$",
        )
        # The fast ones count for --full too, and the other way round.
        self.assertEqual(self.ran_now("--full"), "build ui")
        self.assertIn(
            "ok      lint, test: passed before with exactly these files\n", self.said
        )
        self.assertEqual(self.ran_now("--full") + self.ran_now(), "")
        # What a run through a contract writes, and a commit of the same files.
        self.write({".prime/agent/contracts/a.json": "{}\n"})
        self.git("add", "-A")
        self.git("commit", "-qm", "same files")
        self.assertEqual(self.ran_now("--full"), "")
        self.assertEqual(self.ran_now("--again"), "lint test")
        self.assertEqual(self.ran_now("--again", "--full"), "build lint test ui")
        with mock.patch.dict(os.environ, {"PRIME_CHECK_NO_MEMORY": "1"}):
            self.assertEqual(self.ran_now("--full"), "build lint test ui")
        stored = json.loads(self.passed_file().read_text())
        day_ago = {key: when - 86401 for key, when in stored["checks"].items()}
        self.passed_file().write_text(json.dumps({"checks": day_ago}))
        self.assertEqual(self.ran_now(), "lint test")
        for damaged in ("", "{}", "[]", '{"checks": [1]}', '{"0123": 1.5}'):
            self.passed_file().write_text(
                damaged
            )  # the last one is of an older version
            self.assertEqual(self.ran_now(), "lint test")

    def test_everything_that_a_check_can_read_counts(self) -> None:
        self.counted()
        self.write({"package.json": "{}\n", "b.sh": "x\n"})
        (self.root / "link").symlink_to(self.temp / "outside")
        (self.temp / "outside").write_text("1")
        self.assertEqual(self.ran_now(), "lint test")
        inner = self.root / "inner"
        bins = self.root / "node_modules/.bin"

        def nested() -> None:
            inner.mkdir()
            subprocess.run(["git", "init", "-q", str(inner)], check=True)

        for what, change in (
            ("a changed file", lambda: self.write({"a.txt": "b\n"})),
            ("a new file", lambda: self.write({"new [1] ä.txt": "b\n"})),
            ("another name", lambda: (self.root / "b.sh").rename(self.root / "c.sh")),
            ("line ends", lambda: (self.root / "c.sh").write_bytes(b"x\r\n")),
            ("the mode", lambda: (self.root / "c.sh").chmod(0o755)),
            ("a file is gone", lambda: (self.root / "c.sh").unlink()),
            ("where a link leads", lambda: (self.temp / "outside").write_text("2")),
            ("settings of this computer", lambda: self.write({".env": "A=1\n"})),
            ("generated code", lambda: self.write({"web/generated/a/b.ts": "1\n"})),
            ("a repository inside", nested),
            ("a file of it", lambda: self.write({"inner/x.txt": "1\n"})),
            ("a package", lambda: self.write({"node_modules/.package-lock.json": "1"})),
            (
                "another one",
                lambda: self.write({"node_modules/@a/b/package.json": "1"}),
            ),
            (
                "its version",
                lambda: self.write({"node_modules/@a/b/package.json": "2"}),
            ),
            (
                "an installed one",
                lambda: self.write({".venv/lib/p/s/a-1.dist-info/R": ""}),
            ),
            ("a runtime", lambda: (bins / "node").symlink_to("/bin/true")),
        ):
            with self.subTest(what=what):
                change()
                self.assertEqual(self.ran_now(), "lint test")
                self.assertEqual(self.ran_now(), "")
        with mock.patch.dict(os.environ, {"NODE_OPTIONS": "--x"}):
            self.assertEqual(self.ran_now(), "lint test")
        with mock.patch.dict(os.environ, {"SHOP_URL": "x"}):
            self.assertEqual(self.ran_now(), "lint test")
        # An agent sets the second one, and the hook of the same push does not.
        others = {"SOME_WORD": "x", "PYTHONDONTWRITEBYTECODE": "1"}
        with mock.patch.dict(os.environ, others):
            self.assertEqual(self.ran_now(), "")
        # A switch such as mise starts the version that a file elsewhere names.
        (self.temp / "chosen").write_text("v20\n")
        (bins / "node").unlink()
        self.write({"node_modules/.bin/node": f"#!/bin/sh\ncat {self.temp}/chosen\n"})
        self.assertEqual(self.ran_now(), "lint test")
        (self.temp / "chosen").write_text("v24\n")
        self.assertEqual(self.ran_now(), "lint test")
        self.assertEqual(self.ran_now(), "")
        # A version that is not installed says something else each time.
        self.write({"node_modules/.bin/java": "#!/bin/sh\ndate +%N\nexit 1\n"})
        self.assertEqual(self.ran_now(), "lint test")
        self.assertEqual(self.ran_now(), "")
        # Only the check whose tool is another one.
        self.write({"node_modules/.bin/lint": f"#!/bin/sh\necho lint >>{self.ran}\n"})
        self.assertEqual(self.ran_now(), "lint")
        self.git("add", "a.txt")
        self.git("update-index", "--skip-worktree", "a.txt")  # it hides nothing
        self.write({"a.txt": "c\n"})
        self.assertEqual(self.ran_now(), "lint test")
        self.write({"a.txt": "b\n"})  # as before
        self.assertEqual(self.ran_now(), "")

    def test_git_add_and_a_commit_change_nothing(self) -> None:
        self.counted()
        self.write({"b.txt": "b\n", "c.txt": "c\n"})
        self.git("add", "-A")
        self.git("commit", "-qm", "three files")
        (self.root / "b.txt").unlink()
        (self.root / "c.txt").rename(self.root / "d [1].txt")
        tracked = self.TABLE + '\n"spaces", "git diff --check --cached", FAST'
        self.assertEqual(self.ran_now(table=tracked), "lint test")
        self.write({"e.txt": "spaces  \n"})  # Git does not know it: nobody looks
        self.assertEqual(self.ran_now(table=tracked), "lint test")
        self.git("add", "-A")
        # Only the row that looks at what Git knows.
        self.assertEqual(self.ran_now(table=tracked, code=1), "")
        self.assertIn("FAILED  spaces", self.said)
        self.git("commit", "-qm", "changes")
        self.assertEqual(self.ran_now(table=tracked), "")
        # What such a row sees can change without a new name, too.
        self.write({"a.txt": "spaces  \n"})
        self.assertEqual(self.ran_now(table=tracked), "lint test")
        self.git("add", "a.txt")
        self.assertEqual(self.ran_now(table=tracked, code=1), "")
        self.assertIn("FAILED  spaces", self.said)

    def test_a_tool_whose_python_is_gone_is_named_as_missing(self) -> None:
        self.write({".venv/bin/lint": "#!/nowhere/python\n"})
        code, text = self.check('"lint", "lint", FAST')
        self.assertEqual(code, 1)
        self.assertIn("lint is not installed. Run `", text)

    def test_a_name_with_any_bytes_and_a_file_nobody_can_read(self) -> None:
        self.counted()
        name = os.fsdecode(b"gr\xfcn.txt")
        self.write({name: "1\n", "folder/a.txt": "1\n"})
        self.git("add", "-A")
        shutil.rmtree(self.root / "folder")
        self.write({"folder": "now a file\n"})
        (self.root / "secret").touch(0o000)
        self.assertEqual(self.ran_now(), "lint test")
        self.assertEqual(self.ran_now(), "")
        tool = "#!/bin/sh\nfor f in gr*; do echo more >> $f; done\n"
        self.write({"node_modules/.bin/lint": tool})
        with mock.patch.dict(os.environ, {"PYTHONIOENCODING": "utf-8", "LC_ALL": "C"}):
            self.assertEqual(self.ran_now(), "test")
        self.assertIn("changed meanwhile", self.said)

    def test_after_a_failure_only_what_has_not_passed_runs(self) -> None:
        self.counted()
        (self.temp / "test-fails").touch()
        self.assertEqual(self.ran_now("--full", code=1), "lint test")
        self.assertIn("waits   build: correct what failed above first\n", self.said)
        self.assertEqual(self.ran_now(code=1), "test")
        (self.temp / "test-fails").unlink()
        self.assertEqual(self.ran_now("--full"), "build test ui")
        # A repeat that fails ends the pass from before.
        (self.temp / "lint-fails").touch()
        self.assertEqual(self.ran_now("--again", code=1), "lint test")
        self.assertEqual(self.ran_now(code=1), "lint")
        code, text = self.check('"two", "nowhere", FAST\n"lint", "true", FAST')
        self.assertEqual(code, 1)
        self.assertEqual(
            self.check('"two", "nowhere", FAST\n"lint", "true", FAST')[0], 1
        )

    def test_the_last_checks_get_a_build_of_these_files(self) -> None:
        self.counted()
        (self.temp / "ui-fails").touch()
        self.assertEqual(self.ran_now("--full", code=1), "build lint test ui")
        # dist/ can be of other files by now.
        self.assertEqual(self.ran_now("--full", code=1), "build ui")
        (self.temp / "ui-fails").unlink()
        self.assertEqual(self.ran_now("--full"), "build ui")
        self.assertEqual(self.ran_now("--full"), "")
        # One that has no files to look at needs no build either.
        table = self.TABLE + '\n"pages", "ui {*.none}", LAST'
        self.assertEqual(self.ran_now("--full", table=table), "build lint test ui")
        self.assertEqual(self.ran_now("--full", table=table), "")

    def test_a_pass_counts_only_for_files_that_stayed(self) -> None:
        self.counted()
        writes = self.temp / "writes"
        tool = f"#!/bin/sh\nif test -e {writes}; then echo more >> a.txt; fi\n"
        self.write({"node_modules/.bin/build": tool})
        self.assertEqual(self.ran_now(), "lint test")
        writes.touch()
        # What passed before is about the files before that change.
        self.assertEqual(self.ran_now("--full"), "lint test ui")
        self.assertIn("note    not remembered, a.txt changed meanwhile\n", self.said)
        self.assertIn(
            "A check changed files, so these run now:\nok      lint", self.said
        )
        self.assertEqual(self.ran_now(), "")

    def test_without_git_everything_runs(self) -> None:
        self.counted()
        shutil.rmtree(self.root / ".git")
        for _ in range(2):
            self.assertEqual(self.ran_now("--full"), "build lint test ui")


class UpdateTest(PipelineTest):
    """`setup --update` for the scripts/check of an older version."""

    ROWS = (
        '    ("lint", "ruff check .", FAST),\n'
        "    # Mine: the [slow] one\n"
        '    ("tests (web)", "npm test -- --run", FULL, "web"),\n'
    )

    def setUp(self) -> None:
        super().setUp()
        self.old = pipeline.CHECK.replace(
            "so that you can work on", "so you can work on"
        )
        digest = pipeline.SCAN["check_parts"](self.filled(self.old))[0]
        known = mock.patch.dict(
            pipeline.SCAN["_older_check"].__globals__, OLD_CHECKS={digest}
        )
        known.start()
        self.addCleanup(known.stop)
        listed = mock.patch.dict(pipeline.SCAN, OLD_CHECKS={digest})
        listed.start()
        self.addCleanup(listed.stop)

    def filled(self, text: str) -> str:
        return text.replace("@CHECKS@", self.ROWS).replace("@INSTALL@", "npm ci")

    def update(self, text: str) -> tuple[int, str, str]:
        self.write({"scripts/check": text})
        out = io.StringIO()
        with contextlib.chdir(self.root), contextlib.redirect_stdout(out):
            code = pipeline.main(["setup", "--update"])
        return code, out.getvalue(), self.read("scripts/check")

    def test_an_older_check_gets_this_version_and_keeps_its_table(self) -> None:
        for _ in range(2):  # the second time there is nothing to do
            code, out, new = self.update(self.filled(self.old))
            self.assertEqual((code, new), (0, self.filled(pipeline.CHECK)), out)
            self.assertIn("written: scripts/check. Your table stayed.", out)
        self.assertTrue(os.access(self.root / "scripts/check", os.X_OK))
        code, out, same = self.update(new)
        self.assertEqual((code, same), (0, new))
        self.assertIn("unchanged", out)
        # Nothing else of the pipeline is written.
        self.assertEqual([p.name for p in (self.root / "scripts").iterdir()], ["check"])

    def test_changes_of_the_project_stay(self) -> None:
        for text, said in (
            (self.filled(self.old).replace("VALID = ", "VALID, MINE = 1, "), "kept: "),
            ("#!/bin/sh\nnpm test\n", "nothing written: "),
        ):
            with self.subTest(said=said):
                code, out, new = self.update(text)
                self.assertEqual((code, new), (1, text))
                self.assertTrue(out.startswith(said), out)

    def test_this_version_becomes_an_old_one_with_the_next_change(self) -> None:
        digest = pipeline.SCAN["check_parts"](self.filled(pipeline.CHECK))[0]
        self.assertEqual(
            digest,
            "cb650a3b9b6122f32ad9c6effca52b939371d3f5e1584e11e6b9fc73ff8fae32",
            "CHECK has changed. Was the version with the digest above released? Then "
            "add that digest to OLD_CHECKS in repo_scan.py. Write the new one here",
        )


class SetupTest(PipelineTest):
    web = {
        "package.json": json.dumps(
            {
                "name": "shop",
                "scripts": {"build": "tsc -b && vite build"},
                "engines": {"npm": ">=11.16"},
                "dependencies": {"react": "^19.0.0"},
                "devDependencies": {"vite": "^8.0.0", "typescript": "~7.0.0"},
            }
        ),
        "package-lock.json": "{}",
        "index.html": '<div id="root"></div>\n',
        "src/App.tsx": "export const App = () => {\n  return <main>Shop</main>;\n};\n",
    }

    def test_a_new_web_project(self) -> None:
        sample = {"examples/a.test.ts": 'import { test } from "vitest";\n'}
        self.write(self.web | sample)
        text = self.setup_text()
        table = self.table()
        self.assertEqual(table["types"], ("tsc --noEmit", "fast"))
        self.assertEqual(
            table["format and strict rules"], ("biome ci --error-on-warnings .", "fast")
        )
        self.assertEqual(
            table["linter"],
            ("oxlint --type-aware --deny-warnings --ignore-pattern .prime/", "fast"),
        )
        tests = 'vitest run --exclude "e2e/**" --exclude ".prime/**"'
        self.assertEqual(table["tests"], (tests, "fast"))
        self.assertEqual(table["lock file"], ("npm ci --dry-run", "fast"))
        self.assertEqual(table["build"], ("npm run build", "full"))
        self.assertEqual(table["browser tests"], ("playwright test", "last"))
        self.assertIn("unlisted,unresolved", table["unused files and packages"][0])
        self.assertTrue(os.access(self.root / "scripts/check", os.X_OK))
        self.assertEqual(self.read("scripts/.gitattributes"), "check text eol=lf\n")
        self.assertEqual(
            self.read(".npmrc"),
            "min-release-age=3\nstrict-allow-scripts=true\nengine-strict=true\n",
        )
        options = json.loads(self.read("tsconfig.json"))["compilerOptions"]
        for name in ("strict", "noUncheckedIndexedAccess", "noUnusedLocals", "noEmit"):
            self.assertIs(options[name], True)
        self.assertEqual(options["jsx"], "react-jsx")
        oxlint = json.loads(self.read(".oxlintrc.json"))
        self.assertEqual(oxlint["plugins"], ["typescript", "vitest"])
        rules = oxlint["rules"]
        for rule in (
            "no-empty",
            "no-empty-function",
            "typescript/no-floating-promises",
            "typescript/no-misused-promises",
            "typescript/no-explicit-any",
            "vitest/no-disabled-tests",
            "vitest/no-focused-tests",
            "no-restricted-imports",
        ):
            self.assertIn(rule, rules)
        biome = json.loads(self.read("biome.json"))
        rules = biome["linter"]["rules"]
        self.assertEqual(rules["preset"], "none")
        self.assertEqual(
            rules["suspicious"],
            {"noFocusedTests": "error", "noSkippedTests": "error"},
        )
        self.assertEqual(biome["assist"], {"enabled": False})
        self.assertEqual(biome["plugins"], ["./scripts/no-shell.grit"])
        self.assertIn("`$_.execSync($...)`", self.read("scripts/no-shell.grit"))
        self.assertIn("!**/*.svg", biome["files"]["includes"])
        # ESLint writes its list of excused findings in its own format.
        self.assertIn("!**/eslint-suppressions.json", biome["files"]["includes"])
        self.assertNotIn("css", biome)  # no Tailwind here
        # What is left, in the order in which it works: one list, without another one
        # of supply_chain.py.
        steps = [
            "1. git init",
            "supply_chain.py setup --hook --no-next",
            "npm install -D --ignore-scripts knip @biomejs/biome oxlint oxlint-tsgolint "
            "@types/node vitest @playwright/test @axe-core/playwright",
            "src/<name>.test.ts",
            "main way through, beside e2e/start.spec.ts",
            "write ENVIRONMENT.md as ~/.prime/agent/ENGINEERING.md says, with the line "
            "`Once after cloning: git config --local core.hooksPath .githooks`",
            ". git config --local core.hooksPath .githooks",
            "./scripts/check --full",
            "`node_modules/.bin/biome check --write --linter-enabled=false .` corrects",
            # The proofs run once, after the list: a contract adds them as criteria.
            "\nThen prove the pipeline, once and after the steps above: `python3 "
            "scripts/supply_chain.py --worktree` and `python3 ~/.prime/agent/skills/"
            "delivery-pipeline/pipeline.py prove`. With a contract, run each as `python3 "
            "~/.prime/agent/skills/agentic-code-qa/contract.py run <slug> <criterion> -- "
            "<command>`, for the criterion that `contract.py new` adds in a new project.",
        ]
        places = [text.index(step, text.index("Left to do")) for step in steps]
        self.assertEqual(places, sorted(places))
        self.assertNotRegex(text, r"\d\. python3 .*(prove|--worktree)")
        self.assertNotIn(" typescript", text)  # it is there
        self.assertIn(" @types/react", text)  # React has its types apart
        self.assertNotIn("Next:", text)
        # Old code gets no new format and no excuses: there is none.
        self.assertNotIn("format the old code", text)
        self.assertNotIn("Excuse", text)

    def test_browser_tests_of_a_new_web_project(self) -> None:
        vite = "node_modules/.bin/vite preview --host 127.0.0.1 --port ${port}"
        astro = vite.replace("vite preview", "astro dev")
        for name, scripts, command in (
            (
                "vite",
                {"dev": "vite", "preview": "vite preview"},
                f"`{vite} --strictPort`",
            ),
            ("astro", {"dev": "astro dev"}, f"`{astro}`"),
            # Another preview server of Astro, such as one to look at, would stop it.
            (
                "astro preview",
                {"preview": "astro preview"},
                f"`{astro.replace('dev', 'preview')} --ignore-lock`",
            ),
            ("next", {"dev": "next dev", "start": "next start"}, '"npm run start"'),
        ):
            with self.subTest(name):
                shutil.rmtree(self.root)
                package = {**json.loads(self.web["package.json"]), "scripts": scripts}
                node = {"tsconfig.node.json": '{"include": ["vite.config.ts"]}'}
                self.write(self.web | node | {"package.json": json.dumps(package)})
                text = self.setup_text()
                settings = self.read("playwright.config.ts")
                self.assertIn(f"command: {command},", settings)
                self.assertIn('testDir: "e2e"', settings)
                fixtures = self.read("e2e/fixtures.ts")
                self.assertIn("base.extend<", fixtures)
                # The browser asks for an icon by itself, and a fault names its address.
                self.assertIn('!url.endsWith("/favicon.ico")', fixtures)
                self.assertIn("note(`console: ${message.text()} ${url}`)", fixtures)
                self.assertIn(
                    "expectAccessible(page: Page, known: string[] = [])", fixtures
                )
                self.assertIn(r"toHaveText(/\S/,", self.read("e2e/start.spec.ts"))
                self.assertNotRegex(settings, "FOLDER|SERVE")
                self.assertIn('import process from "node:process";', settings)
                self.assertIn("such as e2e/server.ts, that does", settings)
                self.assertIn('"playwright.config.ts" and "e2e" to "include"', text)
                self.assertIn("main way through, beside e2e/start.spec.ts", text)
        # With settings of its own, the project has its own form.
        (self.root / "e2e/fixtures.ts").unlink()
        self.assertNotIn("written: e2e", self.setup_text())

    def test_a_tsconfig_that_leaves_out_the_browser_tests(self) -> None:
        package = {
            **json.loads(self.web["package.json"]),
            "scripts": {"dev": "vite dev"},
        }
        for include, asked in (
            ('["src", "vite.config.ts"]', True),
            ('["**/*.ts"]', False),
        ):
            with self.subTest(include):
                shutil.rmtree(self.root)
                tsconfig = (
                    f'{{"compilerOptions": {{"strict": true}}, "include": {include}}}'
                )
                self.write(self.web | {"package.json": json.dumps(package)})
                self.write({"tsconfig.json": tsconfig})
                text = self.setup_text()
                line = 'add to tsconfig.json: "playwright.config.ts" and "e2e" to "include"'
                self.assertEqual(line in text, asked, text)

    def test_a_web_page_without_a_start_command(self) -> None:
        # Vite hands out an index.html.
        package = {"name": "site", "devDependencies": {"react-dom": "1"}}
        files = {"index.html": "<main>Hi</main>\n", "menu.js": "export const a = 1;\n"}
        self.write(
            files | {"package.json": json.dumps(package), "package-lock.json": "{}"}
        )
        text = self.setup_text()
        vite = "`node_modules/.bin/vite --host 127.0.0.1 --port ${port} --strictPort`"
        self.assertIn(f"command: {vite},", self.read("playwright.config.ts"))
        self.assertRegex(text, r"npm install -D .* vite\b")
        # Without a page, a person has to say how the program starts.
        (self.root / "index.html").unlink()
        (self.root / "playwright.config.ts").unlink()
        package["dependencies"] = package.pop("devDependencies")
        self.write({"package.json": json.dumps(package)})
        self.assertIn("e2e/<name>.spec.ts with playwright.config.ts", self.setup_text())
        self.assertFalse((self.root / "playwright.config.ts").exists())

    def test_a_second_run_changes_nothing(self) -> None:
        self.write(self.web | PROJECTS[PYTHON] | PROJECTS[GO])
        self.setup_text()
        before = state(self.root)
        text = self.setup_text()
        self.assertEqual(state(self.root), before)
        self.assertNotIn("written", text)
        self.assertNotIn("add to", text)

    def test_project_references_need_a_build(self) -> None:
        self.write(self.web)
        self.write(
            {
                "tsconfig.json": '{"files": [], "references": [{"path": "./a.json"}]}',
                "tsconfig.app.json": '{"compilerOptions": {"strict": true}}',
                "tsconfig.node.json": '{"extends": "./tsconfig.app.json"}',
            }
        )
        text = self.setup_text()
        # Without --noEmit, -b writes .js files beside the sources.
        self.assertEqual(self.table()["types"][0], "tsc -b --noEmit")
        self.assertIn('add to tsconfig.app.json: "noUncheckedIndexedAccess"', text)
        self.assertNotIn("add to tsconfig.json", text)
        self.assertNotIn('add to tsconfig.node.json: "noUnc', text)

    def test_the_tools_of_the_project_stay(self) -> None:
        packages = dict.fromkeys(["eslint", "prettier", "jest", "cypress"], "1")
        data = {"devDependencies": packages, "packageManager": "pnpm@12.0.0"}
        config = "export default [js.configs.recommended];\n"
        files = {"package.json": json.dumps(data), "eslint.config.js": config}
        self.write(files | {"src/a.ts": "export const a = 1;\n"})
        text = self.setup_text()
        commands = " | ".join(self.commands())
        for command in ("eslint --max-warnings 0 .", "prettier --check .", "jest"):
            self.assertIn(command, commands)
        self.assertIn("cypress run", commands)
        for other in ("vitest", "playwright", "npm ci"):
            self.assertNotIn(other, commands)
        self.assertIn(
            "pnpm add -D knip typescript @types/node @biomejs/biome @types/jest; does pnpm "
            "stop with ERR_PNPM_NO_MATURE_MATCHING_VERSION?",
            text,
        )
        # Its packages are not installed yet: first with the settings of the age.
        self.assertLess(text.index("pnpm install: the"), text.index("pnpm add -D"))
        self.assertNotIn("add to eslint.config.js", text)
        self.assertEqual(self.read("eslint.config.js"), config)
        self.assertIn("biome ci --error-on-warnings .", commands)  # its strict rules

    def test_biome_formats_beside_another_linter(self) -> None:
        data = {"devDependencies": {"oxlint": "1"}}
        self.write({"package.json": json.dumps(data), "package-lock.json": "{}"})
        self.write({"a.ts": "export const a = 1;\n"})
        for _ in range(2):  # the second time, biome.json and .oxlintrc.json are there
            text = self.setup_text()
            self.assertIn("oxlint-tsgolint", text)
            self.assertNotIn("add to .oxlintrc.json", text)
            self.assertNotIn("add to biome.json", text)
        self.assertIn(
            '"typescript/no-floating-promises": "error"', self.read(".oxlintrc.json")
        )
        # Biome adds only what Oxlint lacks: the shell commands in each form of import.
        biome = json.loads(self.read("biome.json"))
        self.assertEqual(
            set(biome["linter"]["rules"]), {"preset", "style", "suspicious"}
        )
        # Oxlint sees skipped tests only when they come from vitest or jest.
        self.assertEqual(
            biome["linter"]["rules"]["suspicious"],
            {"noFocusedTests": "error", "noSkippedTests": "error"},
        )
        self.assertEqual(biome["linter"]["rules"]["preset"], "none")
        self.assertEqual(biome["assist"], {"enabled": False})
        self.assertEqual(biome["plugins"], ["./scripts/no-shell.grit"])
        self.assertIn("format and strict rules", self.table())

    def test_biome_beside_a_kept_eslint(self) -> None:
        packages = dict.fromkeys(["eslint", "prettier", "jest"], "1")
        data = {"devDependencies": packages, "packageManager": "pnpm@12.0.0"}
        files = {
            "package.json": json.dumps(data),
            "eslint.config.mjs": "export default [];\n",
        }
        self.write(files | {"src/a.js": "export const a = 1;\n"})
        text = self.setup_text()
        # Its strict rules without typescript-eslint, which needs an older TypeScript.
        self.assertNotIn("typescript-eslint", text)
        self.assertNotIn("add to eslint.config", text)
        biome = json.loads(self.read("biome.json"))
        rules = biome["linter"]["rules"]
        self.assertEqual(rules["preset"], "none")
        self.assertEqual(rules["security"]["noGlobalEval"], "error")
        self.assertEqual(rules["security"]["noDangerouslySetInnerHtml"], "error")
        self.assertEqual(rules["suspicious"]["noSkippedTests"], "error")
        self.assertIn("!**/eslint-suppressions.json", biome["files"]["includes"])
        # ESLint's no-undef does not look at the names of JSX elements.
        self.assertEqual(rules["correctness"], {"noUndeclaredVariables": "error"})
        self.assertIn("jest", biome["javascript"]["globals"])
        # Prettier formats, and the imports stay as they are.
        self.assertEqual(biome["formatter"], {"enabled": False})
        self.assertEqual(biome["assist"], {"enabled": False})
        self.assertEqual(
            self.table()["strict rules"][0], "biome ci --error-on-warnings ."
        )
        self.assertIn(
            "`node_modules/.bin/prettier --write . '!**/.prime/**'` corrects the format",
            text,
        )

    def test_the_test_runner_of_node(self) -> None:
        test = 'import test from "node:test";\ntest("a", () => {});\n'
        files = {"src/a.js": "export const a = 1;\n", "test/a.test.js": test}
        old = '{"scripts": {"test": "echo no test specified && exit 1"}}'
        self.write(files | {"package.json": old})
        text = self.setup_text()
        self.assertEqual(self.table()["tests"][0], "node --test")
        self.assertIn('write "test": "node --test" to "scripts" in package.json', text)
        self.assertNotIn("vitest", text)
        self.assertNotIn("write a first test", text)
        self.assertIn("min-release-age=3", self.read(".npmrc"))
        self.assertIs(
            json.loads(self.read("tsconfig.json"))["compilerOptions"]["checkJs"], True
        )

    def test_the_scripts_of_the_project_are_used_for_tools_unknown_here(self) -> None:
        scripts = {"test": "node --import tsx --test", "lint": "standard"}
        self.write({"package.json": json.dumps({"scripts": scripts})})
        self.write({"a.js": "export {};\n", "a.test.js": 'import "node:test";\n'})
        self.assertNotIn('write "test"', self.setup_text())
        self.assertEqual(self.table()["tests"][0], "npm run test")
        self.assertEqual(self.table()["linter"][0], "npm run lint")

    def test_each_package_manager_of_node(self) -> None:
        for lock, file, setting, install in (
            (
                "pnpm-lock.yaml",
                "pnpm-workspace.yaml",
                "minimumReleaseAge: 4320",
                "pnpm",
            ),
            ("yarn.lock", ".yarnrc.yml", "npmMinimalAgeGate: 3d", "yarn"),
            ("yarn.lock", ".yarnrc.yml", "enableScripts: false", "yarn"),
            ("bun.lock", "bunfig.toml", "[install]\nminimumReleaseAge = 259200", "bun"),
        ):
            with self.subTest(lock=lock):
                root = self.root = self.temp / f"{install}{len(setting)}"
                self.write({"package.json": "{}", lock: "", "a.ts": "export {};\n"})
                text = self.setup_text()
                self.assertIn(f"{setting}\n", self.read(file))
                self.assertRegex(text, rf"\n\d+\. {install} add -")
                command, level = self.table()["lock file"]
                self.assertIn(f"{install} install", command)
                self.assertEqual(level, "full" if install == "yarn" else "fast")
                self.assertFalse((root / ".npmrc").exists())

    def test_settings_that_are_there_only_get_a_hint(self) -> None:
        self.write(self.web | {".npmrc": "min-release-age=7\n"})
        self.write({"biome.json": '{"linter": {"rules": {}}}', ".gitignore": "x\n"})
        before = self.read(".npmrc"), self.read("biome.json"), self.read(".gitignore")
        text = self.setup_text()
        self.assertIn(
            "add to .npmrc: strict-allow-scripts=true, engine-strict=true\n", text
        )
        self.assertIn('add to biome.json: "nursery": {"noFloatingPromises"', text)
        self.assertIn("add to .gitignore, each in its own line: node_modules/", text)
        after = self.read(".npmrc"), self.read("biome.json"), self.read(".gitignore")
        self.assertEqual(after, before)

    def test_a_check_that_is_there(self) -> None:
        scripts = {"unit": "vitest run", "types": "tsc --noEmit"}
        data = {"scripts": scripts, "devDependencies": {"vitest": "5", "knip": "6"}}
        check = "#!/bin/sh\nset -eu\nnpm run types\nnpm run unit\n# biome ci\n"
        self.write({"package.json": json.dumps(data), "scripts/check.sh": check})
        self.write({"package-lock.json": "{}"})
        self.write({"a.ts": "export const a = 1;\n"})
        text = self.setup_text()
        self.assertFalse((self.root / "scripts/check").exists())
        self.assertEqual(self.read("scripts/check.sh"), check)
        self.assertIn("add to scripts/check.sh what it does not run yet:", text)
        self.assertIn("- format and strict rules: `biome ci", text)
        self.assertIn("- linter: `oxlint --type-aware --deny-warnings ", text)
        self.assertIn("- unused files and packages: `knip", text)  # only installed
        self.assertNotIn("- tests: ", text)
        self.assertNotIn("- types: ", text)
        check = "#!/bin/sh\nset -eu\nuv run --locked ruff check .\n"
        root = self.root = self.temp / "python"
        self.write(PROJECTS[PYTHON] | {"scripts/check": check}, root)
        text = self.setup_text()
        self.assertIn("- format: `ruff format --check .`", text)
        self.assertNotIn("- linter: ", text)
        self.assertNotIn("- lock file: ", text)

    def test_a_python_project(self) -> None:
        self.write(PROJECTS[PYTHON])
        text = self.setup_text()
        self.assertEqual(
            self.commands(),
            ["ruff format --check .", "ruff check .", "mypy .", "pytest"]
            + ["deptry . --ignore DEP002,DEP003 --extend-exclude '\\.prime/'"]
            + ["uv lock --check"]
            + [command for command, _ in TEXT_ROWS.values()],
        )
        self.assertEqual(self.table()["packages"][1], "full")
        written = self.read("pyproject.toml")
        self.assertTrue(written.startswith('[project]\nname = "shop"\n\n[tool.ruff]'))
        tool = tomllib.loads(written)["tool"]
        self.assertIs(tool["mypy"]["strict"], True)
        self.assertEqual(tool["uv"]["exclude-newer"], "3 days")
        lint = tool["ruff"]["lint"]
        self.assertEqual(lint["extend-select"], ["S", "ARG001", "BLE", "PGH", "RUF006"])
        self.assertEqual(lint["ignore"], ["S603", "S607"])
        self.assertIs(lint["flake8-bandit"]["check-typed-exception"], True)
        tests = lint["per-file-ignores"]["**/{test_*,*_test,tests,conftest}.py"]
        self.assertEqual(tests, ["S101", "S105", "S106", "ARG001"])
        self.assertEqual(tool["pytest"]["ini_options"]["pythonpath"], [".", "src"])
        self.assertIn("added at the end of: pyproject.toml", text)
        self.assertIn("uv add --dev ruff mypy pytest deptry\n", text)
        self.assertNotIn("has the server users", text)

    def test_a_python_project_with_settings(self) -> None:
        own = '[project]\nname = "shop"\n\n[tool.ruff]\nline-length = 100\n'
        self.write(PROJECTS[PYTHON] | {"pyproject.toml": own})
        text = self.setup_text()
        self.assertEqual(self.read("pyproject.toml"), own)
        for table in ("[tool.ruff.lint]", "[tool.mypy]", "[tool.uv]"):
            self.assertIn(table, text)

    def test_print_is_only_a_leftover_in_a_server(self) -> None:
        files = {
            "pyproject.toml": '[project]\nname = "a"\ndependencies = ["fastapi"]\n'
        }
        page = "<html><body><form><button>Buy</button></form></body></html>\n"
        self.write(files | {"app/main.py": "ONE = 1\n", "app/index.html": page})
        self.assertIn("one for the browser", self.setup_text())
        self.assertIn('"RUF006", "T20"]', self.read("pyproject.toml"))
        self.write({"requirements-dev.txt": "pytest-playwright==1.0\n"})
        self.assertNotIn("one for the browser", self.setup_text())

    def test_python_with_a_list_of_requirements(self) -> None:
        files = {"requirements.txt": "six==1.0\n", "ruff.toml": 'select = ["BLE"]\n'}
        self.write(files | {"app.py": "ONE = 1\n"})
        text = self.setup_text()
        # A new project moves them into pyproject.toml and uv.lock, which also name the
        # packages that these bring. Ruff would not read a second file.
        written = tomllib.loads(self.read("pyproject.toml"))
        self.assertEqual(set(written["tool"]), {"mypy", "pytest", "uv"})
        self.assertEqual(written["project"]["name"], "shop")
        order = ["uv add -r requirements.txt", "uv add --dev ruff mypy pytest"]
        self.assertEqual(sorted(order, key=text.index), order)
        self.assertIn("uv export --no-dev --no-emit-project -o requirements.txt", text)
        self.assertNotIn("uv pip install", text)
        self.assertNotIn("uv pip install", self.read("scripts/check"))
        # The one of a project with commits stays where it is.
        shutil.rmtree(self.root)
        self.write(files | {"app.py": "ONE = 1\n"})
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        text = self.setup_text()
        self.assertNotIn("[project]", self.read("pyproject.toml"))
        order = ["uv add --dev ruff mypy pytest", "uv pip install -r requirements.txt"]
        self.assertEqual(sorted(order, key=text.index), order)

    def test_other_tools_for_python(self) -> None:
        own = '[tool.poetry]\nname = "shop"\n\n[tool.black]\n\n[tool.pyright]\n'
        files = {"pyproject.toml": own, "poetry.lock": "", ".flake8": "[flake8]\n"}
        test = "import unittest\n\n\nclass ATest(unittest.TestCase):\n    pass\n"
        self.write(files | {"shop/a.py": "A = 1\n", "tests/test_a.py": test})
        text = self.setup_text()
        self.assertEqual(
            self.commands(),
            [
                "poetry run black --check . --extend-exclude '/\\.prime/'",
                "poetry run flake8 . --extend-exclude .prime",
                "poetry run pyright",
                "poetry run python -m unittest discover -s tests",
                "poetry run deptry . --ignore DEP002,DEP003 --extend-exclude '\\.prime/'",
                "poetry check --lock",
                *(command for command, _ in TEXT_ROWS.values()),
            ],
        )
        # Poetry keeps its environment in the project, where prove copies it.
        self.assertIn("[virtualenvs]\nin-project = true\n", self.read("poetry.toml"))
        move = 'poetry env remove "$(basename "$(poetry env info -p)")"; poetry install'
        self.assertIn(f"\n3. {move}: Poetry then keeps", text)
        # deptry asks for a Python below 4, and a new Poetry project names none.
        self.assertIn(' deptry --python "<4.0"\n', text)
        self.assertNotIn("ruff", text)
        self.assertEqual(self.read("pyproject.toml"), own)

    def test_go_and_rust(self) -> None:
        self.write(PROJECTS[GO] | PROJECTS[RUST])
        text = self.setup_text()
        self.assertEqual(
            {name: row[:2] for name, row in self.table().items()},
            {
                "format (Go)": ("gofmt -l .", "fast"),
                "types (Go)": ("go vet ./...", "fast"),
                "linter (Go)": (
                    "go tool staticcheck -checks inherit,SA9003 ./...",
                    "fast",
                ),
                "tests (Go)": ("go test ./...", "fast"),
                "swallowed errors (Go)": ("go tool errcheck ./...", "fast"),
                "lock file (Go)": ("go mod tidy -diff", "full"),
                "format (Rust)": ("cargo fmt --all --check", "fast"),
                "types and linter (Rust)": (
                    "cargo clippy --workspace --all-targets --locked -- -D warnings",
                    "fast",
                ),
                "tests (Rust)": ("cargo test --workspace --locked", "fast"),
            }
            | TEXT_ROWS,
        )
        self.assertIn("cargo generate-lockfile", text)
        self.assertNotIn("write a first test", text)
        # errcheck without a list that leaves out Close; go.sum stays tidy.
        self.assertFalse((self.root / "scripts/errcheck.txt").exists())
        tools = "github.com/kisielk/errcheck honnef.co/go/tools/cmd/staticcheck"
        self.assertIn(f"\n3. go get -tool {tools} && go mod tidy. errcheck also", text)
        self.assertIn("`defer func() { _ = f.Close() }()`", text)

    def test_new_versions_wait_with_each_package_manager(self) -> None:
        """`setup` writes what supply_chain.py asks for beside the lock file."""
        chain = pipeline.CHAIN
        locks = {
            "package-lock.json": (JS, "npm", "{}"),
            "pnpm-lock.yaml": (JS, "npm", "lockfileVersion: '9.0'\n"),
            "yarn.lock": (JS, "npm", "\n__metadata:\n  version: 8\n"),
            "bun.lock": (JS, "npm", "{}"),
            "poetry.lock": (PYTHON, "pypi", ""),
            "Cargo.lock": (RUST, "cargo", ""),
        }
        # uv writes the setting into its lock file, and nothing here knows PHP.
        self.assertEqual({*chain["GUARDS"]}, {*locks, "uv.lock", "composer.lock"})
        for lock, (language, kind, text) in locks.items():
            with self.subTest(lock):
                shutil.rmtree(self.root)
                self.write({**PROJECTS[language], lock: text})
                part = chain["Part"]("", kind, "other", "1.0.0", (lock,))
                missing, _ = chain["unguarded"](self.root, [part], [])
                self.assertNotEqual(missing, [])
                text = self.setup_text()
                missing, _ = chain["unguarded"](self.root, [part], [])
                # setup does not change a package.json that is there: it says what to add.
                if lock in pipeline.ENGINES:
                    tool, version = pipeline.ENGINES[lock]
                    line = f'add to package.json: "engines": {{"{tool}": "{version}"}}'
                    self.assertIn(line, text)
                    self.assertEqual(len(missing), 1, missing)
                    self.assertIn("package.json", missing[0])
                else:
                    self.assertEqual(missing, [])

    def test_an_empty_project_needs_a_language(self) -> None:
        code, text = self.call("setup")
        self.assertEqual(code, 2)
        self.assertIn("`setup --language TypeScript`", text)
        code, text = self.call("setup", "--language", "Klingon")
        self.assertEqual(code, 2)
        self.assertIn("unknown language klingon. Known: javascript, typescript", text)
        self.assertEqual(list(self.root.iterdir()), [])
        text = self.setup_text("--language", "TypeScript", "--language", "python")
        self.assertEqual(json.loads(self.read("package.json"))["name"], "shop")
        self.assertEqual(
            tomllib.loads(self.read("pyproject.toml"))["project"]["name"], "shop"
        )
        self.assertIn("types (Python)", self.table())
        self.assertIn("src/<name>.test.ts", text)
        self.assertIn("tests/test_<name>.py", text)

    def test_parts_in_folders(self) -> None:
        front = {f"frontend/{name}": text for name, text in self.web.items()}
        back = {f"backend/{name}": text for name, text in PROJECTS[PYTHON].items()}
        sample = {"examples/a/package.json": "{}", "examples/a/a.ts": "export {};\n"}
        self.write(front | back | sample)
        text = self.setup_text()
        table = self.table()
        self.assertEqual(table["types (frontend)"][2], "frontend")
        self.assertEqual(table["types (backend)"], ("mypy .", "fast", "backend"))
        folders = {row[2] for name, row in table.items() if name not in TEXT_ROWS}
        self.assertEqual(folders, {"frontend", "backend"})
        self.assertEqual(table["links"], TEXT_ROWS["links"])  # once, for all parts
        self.assertIn("(cd frontend && npm install -D ", text)
        self.assertIn("(cd backend && uv add --dev ", text)
        # Biome looks for .gitignore only where it is told to.
        vcs = json.loads(self.read("frontend/biome.json"))["vcs"]
        self.assertEqual(vcs["root"], "..")
        self.assertIn("node_modules/\n", self.read(".gitignore"))

    def test_two_modules_have_their_own_files(self) -> None:
        for part in ("api", "cli"):
            self.write({f"{part}/{n}": text for n, text in PROJECTS[GO].items()})
        (self.root / "cli/price/price_test.go").unlink()
        text = self.setup_text()
        self.assertEqual(self.table()["tests (cli)"][2], "cli")
        errcheck = self.table()["swallowed errors (cli)"][0]
        self.assertEqual(errcheck, "go tool errcheck ./...")
        self.assertEqual(text.count("write a first test that can fail: one for Go"), 1)

    def test_a_language_without_a_template(self) -> None:
        self.write({"app.rb": "puts 1\n"})
        text = self.setup_text()
        self.assertIn("add the checks for Ruby to the table in scripts/check", text)
        self.assertEqual(self.table(), TEXT_ROWS)

    def test_what_the_user_does_not_want_is_left_out(self) -> None:
        no = "Not wanted: types for Python, browser tests, tests for Python\n"
        self.write(self.web | PROJECTS[PYTHON] | {"ENVIRONMENT.md": no})
        text = self.setup_text()
        commands = " | ".join(self.commands())
        for tool in ("mypy", "playwright", "pytest"):
            self.assertNotIn(tool, commands)
            self.assertNotIn(tool, text)
        self.assertIn("tsc --noEmit", commands)
        self.assertIn("write a first test", text)
        self.write({"ENVIRONMENT.md": "Not wanted: tests, browser tests\n"})
        self.assertNotIn("write a first test", self.setup_text())

    def test_a_django_project(self) -> None:
        manage = 'import os\n\nos.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")\n'
        files = {
            "pyproject.toml": '[project]\nname = "shop"\ndependencies = ["django"]\n',
            "manage.py": manage,
            "config/settings.py": "DEBUG = True\n",
            "items/models.py": "ONE = 1\n",
            "items/tests.py": "# Create your tests here.\n",  # what startapp writes
            "items/templates/items/index.html": "<main>{{ items }}</main>\n",
        }
        self.write(files)
        text = self.setup_text()
        self.assertEqual(self.table()["tests"][0], "python manage.py test")
        # A file of that name without a test is no test. `manage.py test` finds one
        # there, and not in a folder without __init__.py.
        self.assertIn("write a first test that can fail: items/tests.py\n", text)
        tool = tomllib.loads(self.read("pyproject.toml"))["tool"]
        self.assertEqual(tool["mypy"]["plugins"], ["mypy_django_plugin.main"])
        self.assertIs(tool["mypy"]["disallow_any_generics"], False)
        self.assertEqual(
            tool["django-stubs"]["django_settings_module"], "config.settings"
        )
        self.assertIn("RUF012", tool["ruff"]["lint"]["ignore"])
        self.assertIn("|request)$", tool["ruff"]["lint"]["dummy-variable-rgx"])
        self.assertEqual(tool["ruff"]["format"]["exclude"], ["**/migrations/*.py"])
        # Without a tests.py: a folder tests/ needs __init__.py for Django.
        self.root = self.temp / "other"
        del files["items/tests.py"], files["items/templates/items/index.html"]
        self.write(files)
        text = self.setup_text()
        self.assertIn(
            "tests/test_<name>.py, beside an empty tests/__init__.py: `manage.py test` "
            "finds tests only in packages",
            text,
        )
        self.assertIn(" 'django-stubs[compatible-mypy]'", text)
        self.assertIn("`django.urls.get_resolver().url_patterns`", text)

    def test_a_python_server_gets_browser_tests(self) -> None:
        app = "from fastapi import FastAPI\n\napp = FastAPI()\n"
        page = "<html><body><main>Shop</main></body></html>\n"
        project = '[project]\nname = "shop"\ndependencies = ["fastapi"]\n'
        for main, start in (
            (
                "app/main.py",
                '"uvicorn",\n    "app.main:app",\n    "--port",\n    "PORT",\n]',
            ),
            (
                "src/shop/api.py",
                '"shop.api:app",\n    "--port",\n    "PORT",\n    "--app-dir",\n    "src",\n]',
            ),
        ):
            with self.subTest(main):
                shutil.rmtree(self.root)
                files = {"pyproject.toml": project, main: app, "app/index.html": page}
                self.write(
                    files | {"tests/test_a.py": "def test_a() -> None:\n    pass\n"}
                )
                text = self.setup_text()
                conftest = self.read("tests/browser/conftest.py")
                self.assertIn(start, conftest)
                self.assertIn('url.endswith("/favicon.ico")', conftest)
                for name in (
                    "tests/browser/conftest.py",
                    "tests/browser/test_start.py",
                ):
                    compile(self.read(name), name, "exec")
                self.assertEqual(self.read("tests/browser/__init__.py"), "")
                self.assertFalse((self.root / "tests/__init__.py").exists())
                table = self.table()
                self.assertEqual(table["tests"][0], "pytest --ignore tests/browser")
                self.assertEqual(
                    table["browser tests"], ("pytest tests/browser", "last")
                )
                self.assertIn(" pytest-playwright uvicorn", text)
                self.assertIn("beside tests/browser/test_start.py", text)
                self.assertIn(
                    "has the server users? Then write a test that calls every route without a login",
                    text,
                )
                self.assertIn("The first can take the routes from `app.routes`", text)
        # Flask, and a project with its own form of browser tests.
        flask = "from flask import Flask\n\napp = Flask(__name__)\n"
        self.write({"app/main.py": flask, "src/shop/api.py": "ONE = 1\n"})
        (self.root / "tests/browser/conftest.py").unlink()
        self.setup_text()
        conftest = self.read("tests/browser/conftest.py")
        self.assertIn(
            '"flask",\n    "--app",\n    "app/main.py:app",\n    "run",', conftest
        )

    def test_a_young_dependency_is_taken_before(self) -> None:
        now = time.time()

        def lock(name: str, days: float) -> str:
            made = time.strftime(
                "%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(now - days * 86400)
            )
            files = f'sdist = {{ url = "x", upload-time = "{made}" }}'
            return f'[[package]]\nname = "{name}"\nversion = "1.0"\n{files}\n\n'

        project = (
            '[project]\nname = "shop"\n'
            'dependencies = ["FastAPI[standard]>=0.169.1; python_version >= \'3.12\'", "six"]\n'
            '[dependency-groups]\ndev = ["pytest>=9"]\nlint = ["black"]\n'
        )
        locked = (
            lock("fastapi", 1)
            + lock("six", 10)
            + lock("pytest", 0.5)
            + lock("black", 2.9)
        )
        self.write({"pyproject.toml": project, "uv.lock": locked, "a.py": "A = 1\n"})
        text = self.setup_text()
        steps = [
            "uv remove fastapi && uv add 'FastAPI[standard]; python_version >= '\"'\"'3.12'\"'\"''",
            "uv remove --dev pytest && uv add --dev pytest: the version of pytest",
            "uv remove --group lint black && uv add --group lint black",
            "uv add --dev ruff mypy deptry",
        ]
        places = [text.index(step) for step in steps]
        self.assertEqual(places, sorted(places))
        self.assertNotIn("remove six", text)
        self.assertIn("younger than three days", text)

    def test_old_code_is_formatted_once_and_excused(self) -> None:
        files = {"package.json": '{"name": "shop"}', "package-lock.json": "{}"}
        self.write(files | {"src/a.js": "export const a = 1\n", "lib/b.py": "B = 1\n"})
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        text = self.setup_text()
        once = text[text.index("format the old code once") :].split("\n")
        biome = "node_modules/.bin/biome check --write --linter-enabled=false"
        self.assertIn(f"`{biome} .`", once[0])
        self.assertIn("`.venv/bin/ruff format .`", once[1])
        # The same in a copy of the last commit, with the tool and settings of here.
        self.assertIn(
            '`git worktree add --detach <tmp> HEAD && (cd <tmp> && "$OLDPWD"/'
            f'{biome} --config-path "$OLDPWD"/biome.json .)`',
            once[0],
        )
        self.assertIn('--config "$OLDPWD"/pyproject.toml .)`', once[1])
        self.assertIn(
            "--diff-filter=MD -I'^\\s*(//|/\\*|\\{/\\*|#)' <tmp>/<folder> <folder>` for each of: src",
            once[0],
        )
        self.assertIn("then `git worktree remove --force <tmp>`", once[0])
        for excuse in (
            'node_modules/.bin/biome lint --suppress --reason="old code" .` until it '
            "changes no file, then the command that corrects the format",
            ".venv/bin/ruff check --add-noqa .",
            "`// @ts-nocheck: old code` in the first line of each file that tsc names",
            "`# mypy: ignore-errors` in the first line",
        ):
            self.assertIn(excuse, text)
        # A formatter that the project has stays, and its code keeps its format.
        kept = {"devDependencies": {"prettier": "3", "eslint": "9"}}
        self.write({"package.json": json.dumps(kept)})
        text = self.setup_text()
        self.assertNotIn("format the old code", text)
        self.assertIn(
            "`node_modules/.bin/eslint --suppress-all . --ignore-pattern .prime/` after "
            'each rule at "warn" is set to "error"',
            text,
        )
        # What it asks for comes before the check that needs it.
        self.assertLess(
            text.index('add to package.json: "engines"'), text.index("--worktree")
        )

    def test_old_code_with_any_name_is_old(self) -> None:
        self.write({"gr\u00f6\u00dfe.py": "B = 1\n", "a b/api.py": "B = 1\n"})
        # As on an old computer, whose names are no UTF-8.
        (self.root / os.fsdecode(b"z\xe4hler.py")).write_bytes(b"B = 1\n")
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        names = "'gr\u00f6\u00dfe.py', 'z\\udce4hler.py', 'a b'"
        command = [sys.executable, "-B", pipeline.__file__, "setup"]
        env = {**os.environ, "LC_ALL": "en_US.UTF-8", "PYTHONUTF8": "0"}
        done = subprocess.run(
            command, cwd=self.root, env=env, capture_output=True, text=True
        )
        text = done.stdout
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(f"for each of: {names}, then `git worktree remove", text)
        self.assertIn("Do old files fail a new check?", text)

    def test_the_comparison_of_old_code_runs_as_it_is_printed(self) -> None:
        place = "my $(x) it's"
        manifest = '[project]\nname = "a"\n'
        self.write({f"{place}/pyproject.toml": manifest, f"{place}/src/a.py": "A=1\n"})
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        [line] = [x for x in self.setup_text().splitlines() if "format the old" in x]
        # Ruff stands here as a script that puts spaces around "=".
        fake = "#!/bin/sh\nfor last; do :; done\n"
        fake += "find \"$last\" -name '*.py' -exec sed -i 's/=/ = /' {} +\n"
        self.write({f"{place}/.venv/bin/ruff": fake})
        again, compare = re.findall(r"`(git (?:worktree add|diff) .*?)`[ ,]", line)
        [name] = re.findall(r"for each of: (.*), then `git worktree remove", line)
        copy = str(self.temp / "copy")
        fix = re.findall(r"before other changes: `(.*?)`, with", line)
        compare = compare.replace("<folder>", name)
        for command in (*fix, again, compare):
            command = command.replace("<tmp>", copy)
            done = subprocess.run(
                ["sh", "-c", command], cwd=self.root, capture_output=True, text=True
            )
            self.assertEqual(done.returncode, 0, f"{command}\n{done.stderr}")
        self.assertEqual(self.read(f"{place}/src/a.py"), "A = 1\n")
        copied = self.temp / "copy" / place / "src/a.py"
        self.assertEqual(copied.read_text(encoding="utf-8"), "A = 1\n")

    def test_install_scripts_are_decided_after_an_install_without_them(self) -> None:
        packages = {"": {}, "node_modules/esbuild": {"hasInstallScript": True}}
        lock = json.dumps({"packages": packages})
        client = {
            "client/package.json": '{"name": "shop"}',
            "client/package-lock.json": lock,
        }
        self.write(client | {"client/a.ts": "export const a = 1;\n"})
        text = self.setup_text()
        # npm stops for a script that is not decided, and decides only for installed ones.
        install = text.index("(cd client && npm install -D --ignore-scripts knip")
        decide = text.index(
            "in client: `npm install-scripts ls` lists the install scripts that are not "
            "decided yet: `npm install-scripts deny <name>` for each"
        )
        self.assertLess(install, decide)
        self.assertNotIn("install-scripts deny esbuild", text)

    def test_the_types_of_packages_without_them(self) -> None:
        package = {
            "dependencies": {"express": "5"},
            "devDependencies": {"jest": "30", "@types/node": "^20"},
        }
        self.write({"package.json": json.dumps(package), "package-lock.json": "{}"})
        self.write({"src/a.ts": "export const a = 1;\n"})
        text = self.setup_text()
        self.assertRegex(text, r"npm install -D .*@types/express @types/jest\b")
        types = json.loads(self.read("tsconfig.json"))["compilerOptions"]["types"]
        self.assertEqual(types, ["node", "jest"])
        self.assertNotIn("@types/node@", text)  # Jest takes it as it is
        package["devDependencies"] = {"@types/node": "^20"}  # vitest wants 22 or later
        self.write({"package.json": json.dumps(package)})
        self.assertIn(" @types/node@", self.setup_text())

    def test_javascript_without_types_and_names_from_nowhere(self) -> None:
        package = {"devDependencies": {"jest": "30", "@biomejs/biome": "2"}}
        self.write({"package.json": json.dumps(package), "package-lock.json": "{}"})
        self.write({"src/a.js": "export const a = 1;\n"})
        self.setup_text()
        biome = json.loads(self.read("biome.json"))
        rules = biome["linter"]["rules"]
        self.assertEqual(rules["correctness"], {"noUndeclaredVariables": "error"})
        self.assertIn("describe", biome["javascript"]["globals"])

    def test_the_scripts_of_the_project_keep_their_options(self) -> None:
        cases = (
            ({"test": "jest --coverage"}, {"jest": "30"}, "tests", "jest --coverage"),
            ({"test": "ng test"}, {"vitest": "4"}, "tests", "npm run test"),
            ({"test": "CI=1 jest"}, {"jest": "30"}, "tests", "npm run test"),
            (
                {"test": "jest --watch"},
                {"jest": "30"},
                "tests",
                r"jest '^(?!(?:.*/)?\.prime/)'",
            ),
            (
                {"check": "svelte-kit sync && svelte-check"},
                {"svelte-check": "4", "svelte": "5"},
                "types",
                "npm run check",
            ),
        )
        for scripts, packages, job, command in cases:
            with self.subTest(scripts):
                shutil.rmtree(self.root)
                data = {"scripts": scripts, "devDependencies": packages}
                self.write(
                    {"package.json": json.dumps(data), "package-lock.json": "{}"}
                )
                self.write({"src/a.ts": "export const a = 1;\n"})
                text = self.setup_text()
                rows = {
                    name.partition(" and ")[0]: row
                    for name, row in self.table().items()
                }
                self.assertEqual(rows[job][0], command)
                self.assertEqual("watches" in text, "--watch" in str(scripts))

    def test_biome_reads_tailwind_and_components(self) -> None:
        packages = {"tailwindcss": "4", "svelte": "5"}
        data = {"devDependencies": packages}
        self.write({"package.json": json.dumps(data), "package-lock.json": "{}"})
        self.write({"src/a.ts": "export const a = 1;\n"})
        self.setup_text()
        biome = json.loads(self.read("biome.json"))
        self.assertEqual(biome["css"], {"parser": {"tailwindDirectives": True}})
        self.assertEqual(biome["html"], {"experimentalFullSupportEnabled": True})
        # vue-tsc writes files without --noEmit, as tsc does.
        self.root = self.temp / "vue"
        self.write({"package.json": json.dumps({"devDependencies": {"vue": "3"}})})
        self.write({"package-lock.json": "{}", "src/a.ts": "export const a = 1;\n"})
        self.setup_text()
        self.assertEqual(self.table()["types"][0], "vue-tsc --noEmit")

    def test_yarn_1(self) -> None:
        lock = "# THIS IS AN AUTOGENERATED FILE.\n# yarn lockfile v1\n"
        self.write({"package.json": '{"name": "shop"}', "yarn.lock": lock})
        self.write({"a.ts": "export const a = 1;\n"})
        self.git("init", "-q")  # a project with a history: its user decides
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        self.git("commit", "-q", "--allow-empty", "-m", "more")
        text = self.setup_text()
        check = "yarn install --frozen-lockfile --ignore-scripts"
        self.assertEqual(self.table()["lock file"], (check, "full"))
        self.assertEqual(self.read(".yarnrc"), "ignore-scripts true\n")
        self.assertFalse((self.root / ".yarnrc.yml").exists())
        self.assertIn("Yarn 1 lets new versions in at once. Ask the user", text)
        self.assertRegex(text, r"\n\d\. yarn add -D knip")

    def test_a_part_inside_another(self) -> None:
        client = {f"client/{name}": text for name, text in self.web.items()}
        server = {"package.json": '{"type": "module"}', "package-lock.json": "{}"}
        self.write(client | server | {"src/server.ts": "export const a = 1;\n"})
        self.setup_text()
        nested = json.loads(self.read("client/biome.json"))
        self.assertIs(list(nested.items())[0][1], False)  # "root": false comes first
        self.assertNotIn("root", json.loads(self.read("biome.json")))
        self.assertIn("client", json.loads(self.read("tsconfig.json"))["exclude"])
        tests = self.table()["tests (JavaScript/TypeScript)"][0]
        self.assertIn(' --exclude "client/**"', tests)

    def test_packages_without_a_lock_file(self) -> None:
        # Such as after `npm create vite`: the settings come before the first install.
        data = {"name": "shop", "dependencies": {"react": "19"}}
        self.write({"package.json": json.dumps(data), "a.ts": "export const a = 1;\n"})
        self.write({".npmrc": "engine-strict=true\n"})  # as SvelteKit writes it
        text = self.setup_text()
        steps = [
            "add to .npmrc: min-release-age=3, strict-allow-scripts=true",
            'add to package.json: "engines": {"npm": ">=11.16"}',
            "npm install --ignore-scripts: the packages of package.json, now with the "
            "settings above",
            "npm install -D --ignore-scripts knip",
        ]
        places = [text.index(step) for step in steps]
        self.assertEqual(places, sorted(places))
        # The manager that ran the scaffold, when the project names none.
        shutil.rmtree(self.root)
        self.write({"package.json": json.dumps(data), "a.ts": "export const a = 1;\n"})
        agent = {"npm_config_user_agent": "pnpm/10.34.0 npm/? node/v26.15.1 linux x64"}
        with mock.patch.dict(os.environ, agent):
            text = self.setup_text()
        self.assertIn("pnpm install: the packages of package.json", text)
        self.assertIn("minimumReleaseAge: 4320", self.read("pnpm-workspace.yaml"))

    def test_a_server_on_a_fixed_port_with_users(self) -> None:
        data = {
            "scripts": {"start": "node src/server.js"},
            "dependencies": {"express": "5"},
        }
        server = "import express from 'express';\nexpress().listen(3000);\n"
        self.write({"package.json": json.dumps(data), "package-lock.json": "{}"})
        self.write({"src/server.js": server, "public/index.html": "<main>Hi</main>\n"})
        text = self.setup_text()
        self.assertIn("src/server.js listens on a fixed port", text)
        self.assertIn("The first can take the routes from `app.router.stack`", text)
        self.assertIn("PORT and hand out the page", self.read("playwright.config.ts"))

    def test_ty_has_no_strict_mode(self) -> None:
        own = '[project]\nname = "shop"\n\n[tool.ty]\n'
        self.write(PROJECTS[PYTHON] | {"pyproject.toml": own})
        self.setup_text()
        self.assertEqual(
            self.table()["types"][0], "ty check --error-on-warning --exclude .prime/"
        )
        self.assertIn('"RUF006", "ANN"]', self.read("pyproject.toml"))

    def test_what_the_tools_that_are_there_change(self) -> None:
        # Its own folder for the browser tests stays out of the unit tests.
        config = 'export default { testDir: "./tests/e2e" };\n'
        data = {
            "devDependencies": {
                "vitest": "4",
                "@playwright/test": "1",
                "eslint": "9",
                "oxlint": "1",
            }
        }
        self.write({"package.json": json.dumps(data), "package-lock.json": "{}"})
        self.write(
            {"playwright.config.ts": config, "src/a.ts": "export const a = 1;\n"}
        )
        self.setup_text()
        table = self.table()
        self.assertEqual(
            table["tests"][0],
            'vitest run --exclude "tests/e2e/**" --exclude ".prime/**"',
        )
        # Two linters can look for different mistakes.
        commands = self.commands()
        self.assertIn(
            "oxlint --type-aware --deny-warnings --ignore-pattern .prime/", commands
        )
        self.assertIn("eslint --max-warnings 0 . --ignore-pattern .prime/", commands)
        # Ruff only formats here, and a Poetry project with .venv needs no `poetry run`.
        root = self.root = self.temp / "python"
        own = '[tool.poetry]\nname = "shop"\n'
        files = {"pyproject.toml": own, "poetry.lock": "", ".venv/bin/python": ""}
        no = {"ENVIRONMENT.md": "Not wanted: linter for Python\n"}
        self.write(PROJECTS[PYTHON] | files | no, root)
        text = self.setup_text()
        self.assertIn("ruff format --check .", self.commands())
        self.assertNotIn("ruff check .", self.commands())
        written = self.read("pyproject.toml")
        self.assertIn("[tool.ruff]\n", written)
        self.assertNotIn('"BLE"', written)
        self.assertNotIn("poetry run", " ".join(self.commands()))
        self.assertIn("poetry add --group dev ruff", text)

    def test_settings_of_python_tools_in_other_files(self) -> None:
        pytest = "[tool:pytest]\ntestpaths = tests\nmarkers =\n    slow: a slow one\n"
        files = {"setup.cfg": pytest + "\n[mypy]\nplugins = a.plugin\n"}
        self.write(PROJECTS[PYTHON] | files)
        text = self.setup_text()
        tool = tomllib.loads(self.read("pyproject.toml"))["tool"]
        # pytest and mypy read pyproject.toml first, and would leave out setup.cfg.
        self.assertNotIn("pytest", tool)
        self.assertNotIn("mypy", tool)
        self.assertIn("ruff", tool)
        line = "add what is missing of this to setup.cfg, in the form of that file:\n"
        self.assertIn(line + "   [tool.pytest.ini_options]", text)
        self.assertIn(line + "   [tool.mypy]", text)
        shutil.rmtree(self.root)
        self.write(PROJECTS[PYTHON] | {"tox.ini": "[tox]\n\n[pytest]\naddopts = -q\n"})
        text = self.setup_text()
        self.assertNotIn("pytest", tomllib.loads(self.read("pyproject.toml"))["tool"])
        self.assertIn("add what is missing of this to tox.ini", text)

    def test_browser_tests_beside_the_tests_that_are_there(self) -> None:
        app = "from fastapi import FastAPI\n\napp = FastAPI()\n"
        project = '[project]\nname = "shop"\ndependencies = ["fastapi"]\n'
        own = "from helpers import ONE\n\n\ndef test_a() -> None:\n    assert ONE\n"
        mine = "def test_mine() -> None:\n    pass\n"
        self.write({"pyproject.toml": project, "app/main.py": app})
        self.write(
            {"app/index.html": "<main>Shop</main>\n", "tests/helpers.py": "ONE = 1\n"}
        )
        self.write({"tests/test_a.py": own, "tests/browser/test_start.py": mine})
        self.setup_text()
        # A tests/__init__.py would make `from helpers import ONE` fail.
        self.assertFalse((self.root / "tests/__init__.py").exists())
        self.assertEqual(self.read("tests/browser/__init__.py"), "")
        self.assertEqual(self.read("tests/browser/test_start.py"), mine)

    def test_browser_files_that_are_there_stay(self) -> None:
        mine = 'import { test } from "@playwright/test";\n'
        package = {**json.loads(self.web["package.json"]), "scripts": {"dev": "vite"}}
        self.write(
            self.web | {"package.json": json.dumps(package), "e2e/start.spec.ts": mine}
        )
        text = self.setup_text()
        self.assertEqual(self.read("e2e/start.spec.ts"), mine)
        self.assertNotIn("written: e2e/start.spec.ts", text)
        self.assertIn("written: e2e/fixtures.ts", text)

    def test_new_versions_wait_before_a_young_one_is_taken_again(self) -> None:
        made = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))
        lock = f'[[package]]\nname = "fastapi"\nversion = "1"\nsdist = {{ upload-time = "{made}" }}\n'
        own = '[project]\nname = "shop"\ndependencies = ["fastapi"]\n\n[tool.ruff]\n'
        self.write({"pyproject.toml": own, "uv.lock": lock, "a.py": "A = 1\n"})
        text = self.setup_text()
        wait = text.index('exclude-newer = "3 days"')
        self.assertLess(wait, text.index("uv remove fastapi && uv add fastapi"))

    def test_engines_that_the_node_here_does_not_fit(self) -> None:
        for wanted, asked in (("20.x", True), (">=20", False)):
            with self.subTest(wanted):
                shutil.rmtree(self.root)
                data = {"name": "shop", "engines": {"node": wanted, "npm": ">=11.16"}}
                self.write(
                    {"package.json": json.dumps(data), "package-lock.json": "{}"}
                )
                self.write({"a.ts": "export const a = 1;\n"})
                with mock.patch.object(pipeline, "_node_major", return_value="26"):
                    text = self.setup_text()
                line = 'asks for Node.js 20.x in "engines", and this computer has 26'
                self.assertEqual(line in text, asked, text)

    def test_the_proof_of_the_packages_only_with_packages(self) -> None:
        self.write({"app.rb": "puts 1\n"})
        text = self.setup_text()
        self.assertNotIn("supply_chain.py --worktree", text)
        self.assertIn(
            "Then prove the pipeline, once and after the steps above: `python3", text
        )

    def test_the_plugin_knows_each_name_of_the_module(self) -> None:
        grit = pipeline.NO_SHELL
        # Such as `import * as proc from "node:child_process"; proc.exec(text)`.
        self.assertIn("`$shell.exec($...)` where {", grit)
        self.assertIn("`import * as $shell from $source`", grit)
        self.assertIn("`{ exec: $run } = require($source)`", grit)
        self.assertIn("`require($source).$method($...)`", grit)
        self.assertIn("contains `shell: true`", grit)  # spawn and execFile
        self.assertIn('contains `["-c", $_]`', grit)  # execFile("sh", ["-c", text])
        # A group that captures makes Biome stop with an error of the plugin instead of
        # the message.
        self.assertEqual(grit.count("(?:node:)?child_process"), 4)
        self.assertNotIn("(node:)?", grit)
        # In the form of Biome's formatter, which checks it too: one item per line.
        self.assertNotRegex(grit, r"`[^`\n]*`, `")
        self.assertIn(pipeline.SHELL, grit)

    def test_formats_of_other_languages_in_the_proof(self) -> None:
        go = {
            "go.mod": "module example.invalid/shop\n",
            "price/price.go": "package price\n",
        }
        rust = {
            "Cargo.toml": '[package]\nname = "shop"\n',
            "src/main.rs": "fn main() {}\n",
        }
        for files, command in ((go, "gofmt -w ."), (rust, "cargo fmt --all")):
            with self.subTest(command):
                shutil.rmtree(self.root)
                self.write(files)
                self.git("init", "-q")
                self.git("add", "-A")
                self.git("commit", "-qm", "old code")
                self.git("commit", "-q", "--allow-empty", "-m", "more")
                text = self.setup_text()
                # gofmt and cargo fmt take no settings file: they read the copy's own.
                self.assertIn(f"(cd <tmp> && {command})`", text)

    def test_the_hook_of_the_project_stays_its_own(self) -> None:
        self.write(PROJECTS[PYTHON] | {".githooks/pre-push": "#!/bin/sh\nmake check\n"})
        self.git("init", "-q")
        code, text = self.call("setup")
        self.assertNotIn("core.hooksPath", text.partition("Left to do")[2])
        self.assertNotIn("Once after cloning", text)

    def test_other_names_of_lock_and_settings_files(self) -> None:
        data = {"name": "shop", "dependencies": {"react": "19"}}
        self.write({"package.json": json.dumps(data), "npm-shrinkwrap.json": "{}"})
        self.write({"a.ts": "export const a = 1;\n"})
        self.assertNotIn(
            "npm install --ignore-scripts: the packages", self.setup_text()
        )
        self.root = self.temp / "python"
        self.write(PROJECTS[PYTHON] | {"pytest.toml": "[pytest]\naddopts = []\n"})
        text = self.setup_text()
        self.assertIn("add what is missing of this to pytest.toml", text)

    def test_a_check_of_the_project_that_runs_a_tool_in_one_way(self) -> None:
        app = "from fastapi import FastAPI\n\napp = FastAPI()\n"
        project = '[project]\nname = "shop"\ndependencies = ["fastapi"]\n'
        check = (
            "#!/bin/sh\nset -eu\nruff format --check .\nruff check .\nmypy .\npytest\n"
        )
        check += "deptry .\nuv lock --check\n"
        self.write(
            {"pyproject.toml": project, "app/main.py": app, "scripts/check": check}
        )
        self.write(
            {
                "app/index.html": "<main>Shop</main>\n",
                "tests/test_a.py": "def test_a() -> None:\n    pass\n",
            }
        )
        text = self.setup_text()
        # pytest runs twice now: the browser tests apart from the others.
        self.assertIn("- tests: `pytest --ignore tests/browser`", text)
        self.assertIn("- browser tests: `pytest tests/browser`", text)
        self.assertNotIn("- types:", text)

    def test_a_server_that_has_no_source_yet(self) -> None:
        client = {f"client/{name}": text for name, text in self.web.items()}
        data = {"name": "api", "dependencies": {"express": "5"}}
        server = {
            "server/package.json": json.dumps(data),
            "server/package-lock.json": "{}",
        }
        self.write(client | server)
        text = self.setup_text()
        # Its checks come before its first feature.
        self.assertIn("tests (server)", self.table())
        self.assertTrue((self.root / "server/biome.json").is_file())
        self.assertIn("`app.router.stack`", text)

    def test_a_part_that_came_after_the_check(self) -> None:
        client = {f"client/{name}": text for name, text in self.web.items()}
        self.write(client)
        self.setup_text()
        self.write(
            {"server/package.json": '{"name": "api"}', "server/package-lock.json": "{}"}
        )
        self.write({"server/src/app.ts": "export const a = 1;\n"})
        text = self.setup_text()
        self.assertIn("add to scripts/check what it does not run yet:", text)
        self.assertIn("- tests (server): `vitest run`", text)
        # prove names the missing rows, not a tsconfig.
        self.write({"scripts/check": sign_check(SIGNS[JS])}, self.root)
        check = sign_check(SIGNS[JS], where="client")
        self.write({"scripts/check": check})
        self.write({"client/src/b.ts": "export const b = 1;\n"})
        code, text = self.call("prove")
        self.assertEqual(code, 1, text)
        self.assertIn(
            "the check has no rows for server: run `pipeline.py setup` again", text
        )

    def test_what_a_kept_linter_does_not_stop(self) -> None:
        data = {"devDependencies": {"eslint": "9"}}
        self.write({"package.json": json.dumps(data), "package-lock.json": "{}"})
        self.write({"src/a.ts": "export const a = 1;\n"})
        self.setup_text()
        rules = json.loads(self.read("biome.json"))["linter"]["rules"]
        self.assertEqual(
            rules["suspicious"]["noDebugger"], "error"
        )  # Next.js lets it in
        oxlint = {"devDependencies": {"oxlint": "1"}}
        self.root = self.temp / "oxlint"
        self.write({"package.json": json.dumps(oxlint), "package-lock.json": "{}"})
        self.write(
            {
                "src/a.ts": "export const a = 1;\n",
                ".oxlintrc.json": '{"rules": {"no-empty": "error"}}',
            }
        )
        text = self.setup_text()
        self.assertIn('"no-empty-function": "error"', text)
        self.assertNotIn('add to .oxlintrc.json: "no-empty": "error"', text)

    def test_a_scaffold_that_made_its_own_commit_is_no_old_code(self) -> None:
        self.write(self.web | {"src/main.tsx": "export const main = 1;\n"})
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "Initial commit from Create Next App")
        text = self.setup_text()
        self.assertNotIn("format the old code", text)
        self.assertNotIn("Excuse", text)

    def test_steps_that_stay_until_they_are_done(self) -> None:
        package = {**json.loads(self.web["package.json"]), "scripts": {"dev": "vite"}}
        node = {"tsconfig.node.json": '{"include": ["vite.config.ts"]}'}
        self.write(self.web | node | {"package.json": json.dumps(package)})
        line = (
            'add to tsconfig.node.json: "playwright.config.ts" and "e2e" to "include"'
        )
        self.assertIn(line, self.setup_text())
        self.assertIn(line, self.setup_text())  # the second time too
        # Its settings import node:fs and node:process.
        self.assertIn(" @types/node", self.setup_text())

    def test_hints_for_parts_of_a_scaffold(self) -> None:
        data = {"name": "site", "imports": {"#lib": "./src/lib/index.js"}}
        data["devDependencies"] = {"svelte": "5", "@sveltejs/kit": "2"}
        data["engines"] = {"node": ">=22"}
        self.write({"package.json": json.dumps(data), "package-lock.json": "{}"})
        self.write({"src/lib/index.ts": "export {};\n"})
        text = self.setup_text()
        self.assertIn('aria-hidden="true"', text)
        self.assertIn('name it in "entry" of knip.json', text)
        # There is an "engines" already: one more name in it, not a second "engines".
        self.assertIn('add "npm": ">=11.16" to "engines" in package.json', text)

    def test_yarn_1_in_a_new_project(self) -> None:
        lock = "# THIS IS AN AUTOGENERATED FILE.\n# yarn lockfile v1\n"
        self.write({"package.json": '{"name": "shop"}', "yarn.lock": lock})
        self.write({"a.ts": "export const a = 1;\n"})
        before = state(self.root)
        text = self.setup_text()
        # It moves to npm first, so that npm's settings come before its install.
        self.assertIn(
            "\n1. Yarn 1 lets new versions in at once. Move to npm now: `rm -rf yarn.lock "
            "node_modules`, then run this setup again\n",
            text,
        )
        self.assertNotIn("\n2. ", text)
        self.assertEqual(state(self.root), before)

    def test_poetry_right_after_poetry_new(self) -> None:
        project = (
            '[project]\nname = "poe"\nrequires-python = ">=3.11"\ndependencies = []\n\n'
        )
        project += '[build-system]\nrequires = ["poetry-core>=2.0.0,<3.0.0"]\n'
        project += 'build-backend = "poetry.core.masonry.api"\n'
        self.write({"pyproject.toml": project, "poe/a.py": "A = 1\n"})
        text = self.setup_text()
        # Poetry 2 writes no [tool.poetry] and no lock file yet.
        steps = [
            "poetry lock: the lock file",
            "poetry env remove",
            "poetry add --group dev",
        ]
        places = [text.index(step) for step in steps]
        self.assertEqual(places, sorted(places))
        self.assertNotIn("uv add", text)
        self.assertIn("poetry check --lock", self.commands())
        self.assertIn("in-project = true", self.read("poetry.toml"))

    def test_the_database_of_django_stays_out_of_git(self) -> None:
        manage = 'import os\n\nos.environ.setdefault("DJANGO_SETTINGS_MODULE", "site.settings")\n'
        sqlite = 'DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3"}}\n'
        project = '[project]\nname = "site"\ndependencies = ["django"]\n'
        self.write(
            {"pyproject.toml": project, "manage.py": manage, "site/settings.py": sqlite}
        )
        self.setup_text()
        self.assertIn("\ndb.sqlite3\n", "\n" + self.read(".gitignore"))
        self.assertNotIn("db.sqlite3/", self.read(".gitignore"))

    def test_a_row_of_the_check_that_has_to_change(self) -> None:
        app = "from fastapi import FastAPI\n\napp = FastAPI()\n"
        project = '[project]\nname = "shop"\ndependencies = ["fastapi"]\n'
        self.write({"pyproject.toml": project, "app/main.py": app})
        self.write({"tests/test_a.py": "def test_a() -> None:\n    pass\n"})
        self.setup_text()  # no page yet: pytest runs everything
        self.assertIn('("tests", "pytest", FAST)', self.read("scripts/check"))
        self.write({"app/index.html": "<main>Shop</main>\n"})
        text = self.setup_text()
        self.assertIn(
            "- tests: change `pytest` to `pytest --ignore tests/browser`", text
        )
        self.assertIn("- browser tests: `pytest tests/browser`", text)
        # Done as it says, nothing is left.
        check = self.read("scripts/check").replace(
            '("tests", "pytest", FAST)',
            '("tests", "pytest --ignore tests/browser", FAST),\n'
            '    ("browser tests", "pytest tests/browser", LAST)',
        )
        self.write({"scripts/check": check})
        self.assertNotIn("scripts/check what it does not run", self.setup_text())

    def test_a_second_run_with_two_parts_of_the_same_tools(self) -> None:
        for part in ("client", "admin"):
            package = {
                **json.loads(self.web["package.json"]),
                "scripts": {"dev": "vite"},
            }
            files = self.web | {"package.json": json.dumps(package)}
            self.write({f"{part}/{name}": text for name, text in files.items()})
        self.setup_text()
        text = self.setup_text()
        self.assertNotIn("what it does not run yet", text)
        # The step for the first browser test stays until there is one.
        self.assertIn("main way through, beside client/e2e/start.spec.ts", text)

    def test_eslint_without_its_react_plugin(self) -> None:
        data = {"devDependencies": {"eslint": "9"}, "dependencies": {"react": "19"}}
        self.write({"package.json": json.dumps(data), "package-lock.json": "{}"})
        self.write(
            {
                "eslint.config.mjs": "export default [];\n",
                "src/App.jsx": "export const App = () => <main />;\n",
            }
        )
        self.assertIn('varsIgnorePattern: "^[A-Z_]"', self.setup_text())
        self.write(
            {
                "eslint.config.mjs": 'import react from "eslint-plugin-react";\nexport default [react];\n'
            }
        )
        self.assertNotIn("varsIgnorePattern", self.setup_text())

    def test_yarn_1_named_by_corepack_moves_to_npm_once(self) -> None:
        package = {"name": "shop", "packageManager": "yarn@1.22.22"}
        lock = "# THIS IS AN AUTOGENERATED FILE.\n# yarn lockfile v1\n"
        self.write({"package.json": json.dumps(package), "yarn.lock": lock})
        self.write({"a.ts": "export const a = 1;\n"})
        text = self.setup_text()
        again = "rm -rf yarn.lock node_modules && npm pkg delete packageManager"
        self.assertIn(f"Move to npm now: `{again}`", text)
        # Done as it says, the next run takes the way of npm.
        (self.root / "yarn.lock").unlink()
        self.write({"package.json": '{"name": "shop"}'})
        text = self.setup_text()
        self.assertNotIn("Yarn 1", text)
        self.assertIn("npm install -D --ignore-scripts", text)

    def test_build_backends_that_choose_no_manager(self) -> None:
        project = '[project]\nname = "api"\ndependencies = []\n\n[build-system]\n'
        project += 'requires = ["pdm-backend"]\nbuild-backend = "pdm.backend"\n'
        self.write({"pyproject.toml": project, "api/a.py": "A = 1\n"})
        text = self.setup_text()
        self.assertIn("uv add --dev", text)
        self.assertNotIn("pdm", text)

    def test_a_database_that_is_ignored_already(self) -> None:
        manage = 'import os\n\nos.environ.setdefault("DJANGO_SETTINGS_MODULE", "site.settings")\n'
        sqlite = 'DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3"}}\n'
        project = '[project]\nname = "site"\ndependencies = ["django"]\n'
        files = {
            "pyproject.toml": project,
            "manage.py": manage,
            "site/settings.py": sqlite,
        }
        self.write(files | {".gitignore": ".venv/\n__pycache__/\n*.sqlite3\n"})
        self.assertNotIn("db.sqlite3", self.setup_text())

    def test_a_server_that_has_the_tests_of_its_users(self) -> None:
        data = {"name": "api", "dependencies": {"express": "5"}}
        self.write({"package.json": json.dumps(data), "package-lock.json": "{}"})
        self.write({"src/app.ts": "export const app = 1;\n"})
        self.assertIn("has the server users?", self.setup_text())
        tests = 'test("refuses every route without a login", () => app.router.stack);\n'
        self.write({"src/app.test.ts": tests})
        self.assertIn("has the server users?", self.setup_text())  # one of the two
        tests += 'test("keeps the bookings of one user from another", () => {});\n'
        self.write({"src/app.test.ts": tests})
        self.assertNotIn("has the server users?", self.setup_text())

    def test_with_git_the_other_script_adds_its_part(self) -> None:
        self.write(PROJECTS[JS])
        self.git("init", "-q")

        def run() -> str:
            command = [sys.executable, "-B", pipeline.__file__, "setup"]
            done = subprocess.run(
                command, cwd=self.root, capture_output=True, text=True, check=True
            )
            return done.stdout

        text = run()
        self.assertTrue((self.root / ".githooks/pre-push").is_file())
        # Its lines stand where it ran, before the list.
        parts = ("written: biome.json", "written: .githooks", "Left to do")
        lines = [text.index(part) for part in parts]
        self.assertEqual(lines, sorted(lines))
        self.assertNotIn("git init", text)
        self.assertIn("git config --local core.hooksPath .githooks\n", text)
        self.git("config", "--local", "core.hooksPath", ".githooks")
        last = run().partition("Left to do")[2]
        self.assertNotRegex(last, r"\d\. git config --local core.hooksPath")
        self.assertNotIn("supply_chain.py setup", last)
        self.assertIn("write ENVIRONMENT.md as", last)
        self.write(
            {
                "ENVIRONMENT.md": "Once after cloning: `git config --local core.hooksPath .githooks`\n"
            }
        )
        self.assertNotIn("ENVIRONMENT.md", run().partition("Left to do")[2])
        # When the other one fails, that is not lost between the lines.
        (self.root / "scripts/supply_chain.py").unlink()
        (self.root / "scripts/supply_chain.py").mkdir()
        self.assertIn("1. correct what it says above, then python3 ", run())

    def test_a_project_that_does_not_want_git(self) -> None:
        files = {"README.md": "# Shop\n", "package.json": '{"name": "shop"}'}
        self.write(files | {"src/a.js": "export const a = 1;\n"})
        self.assertIn("1. git init\n2. python3 ", self.setup_text())
        self.write({"ENVIRONMENT.md": "Not wanted: Git\n"})
        text = self.setup_text().partition("Left to do")[2]
        # No step that needs a repository, such as the scan and its hook.
        self.assertNotRegex(text, r"\bgit (?:init|config)\b|hooksPath|supply_chain")
        self.assertIn("./scripts/check --full, and correct", text)

    def test_the_checks_of_the_text_pass_without_git(self) -> None:
        files = {"README.md": "# Shop\n\n[a](docs/a.md)\n", "docs/a.md": "# A\n"}
        self.write(files | {"ENVIRONMENT.md": "Not wanted: Git\n"})
        self.setup_text()
        self.assertEqual(self.table(), TEXT_ROWS)
        code, text = self.call("prove")
        self.assertEqual(code, 0, text)
        self.assertIn("stops 2 of 2 mistakes", text)

    def test_the_steps_name_the_root_when_setup_runs_in_an_inner_folder(self) -> None:
        self.root = self.temp / "my shop"
        self.write(PROJECTS[PYTHON])
        self.git("init", "-q")
        begin = "\nLeft to do, in this order:\n"
        self.assertIn(begin, self.setup_text())
        code, text = self.call("setup", root=self.root / "src/shop")
        self.assertEqual(code, 0, text)
        there = f"\nLeft to do, in this order, after `cd '{self.root}'`:\n"
        self.assertIn(there, text)
        self.assertNotIn(begin, text)

    def test_setup_writes_nothing_outside_of_the_project(self) -> None:
        outside = self.temp / "shared"
        outside.mkdir()
        self.write({"app.py": "ONE = 1\n"})
        for name in ("scripts", ".gitignore"):
            with self.subTest(name=name):
                link, target = self.root / name, outside / name
                if name == "scripts":
                    target.mkdir()
                link.symlink_to(target)
                code, text = self.call("setup")
                self.assertEqual(code, 2, text)
                self.assertIn("was not written: a link leads out of this project", text)
                self.assertEqual([x for x in outside.rglob("*") if x.is_file()], [])
                link.unlink()
                if name == "scripts":  # before anything was written
                    self.assertEqual([x.name for x in self.root.iterdir()], ["app.py"])
        # A link to another folder of the project is no problem.
        (self.root / "scripts").rename(self.root / "tools")
        (self.root / "scripts").symlink_to("tools")
        self.setup_text()
        self.assertTrue((self.root / "tools/check").is_file())

    def test_setup_new_languages_in_a_new_repository(self) -> None:
        pssa = (
            'pwsh -NoProfile -NonInteractive -Command "Invoke-ScriptAnalyzer -Path . '
            '-Recurse -Settings ./PSScriptAnalyzerSettings.psd1 -EnableExit"'
        )
        docker = "hadolint {Dockerfile,*.Dockerfile,Dockerfile.*,Containerfile,"
        docker += "*.Containerfile,Containerfile.*,!*.dockerignore}"
        build = "dotnet build --no-incremental -warnaserror --artifacts-path .artifacts/build"
        rows = {
            "PowerShell": {
                "linter": (pssa, "fast"),
                "tests": (
                    'pwsh -NoProfile -NonInteractive -Command "Invoke-Pester -CI"',
                    "fast",
                ),
            },
            "Bicep": {
                "types and linter": ('bicep lint --pattern "**/*.bicep"', "fast")
            },
            "Dockerfile": {"linter": (docker, "fast")},
            "Shell": {"linter": ("shellcheck {*.sh,*.bash}", "fast")},
            ".NET": {
                "format": (
                    "dotnet format whitespace --folder --verify-no-changes",
                    "fast",
                ),
                "types and linter": (build, "fast"),
                "tests": ("dotnet test --artifacts-path .artifacts/test", "fast"),
            },
            "Blood": {
                "types": ("blood --db .blood/check check", "fast"),
                "linter": ("blood --db .blood/lint lint", "fast"),
                "tests": ("blood --db .blood/test test", "fast"),
            },
        }
        for language, files in OTHER_PROJECTS.items():
            with self.subTest(language=language):
                self.root = self.temp / language.strip(".")
                self.write(files)
                text = self.setup_text()
                self.assertEqual(self.table(), rows[language] | TEXT_ROWS)
                self.assertEqual(self.read("scripts/check_text.py"), pipeline.TEXT)
                self.assertNotIn("This script knows none", text)
                self.assertNotIn("write a first test", text)
        self.assertIn(
            "Severity = @('Error', 'Warning')",
            self.read("../PowerShell/PSScriptAnalyzerSettings.psd1"),
        )
        self.assertIn("testResults.xml", self.read("../PowerShell/.gitignore"))
        rules = json.loads(self.read("../Bicep/bicepconfig.json"))["analyzers"]["core"][
            "rules"
        ]
        self.assertEqual(rules["no-unused-vars"], {"level": "error"})
        self.assertEqual(self.read("../NET/.gitignore"), "bin/\nobj/\n.artifacts/\n")
        self.assertIn('INSTALL = "dotnet restore"', self.read("../NET/scripts/check"))
        self.assertEqual(self.read("../Blood/.gitignore"), ".blood/\n")
        # The tools of the project leave the script of the text alone.
        self.root = self.temp / "python"
        self.write(PROJECTS[PYTHON])
        self.setup_text()
        tool = tomllib.loads(self.read("pyproject.toml"))["tool"]
        self.assertIn("scripts/check_text.py", tool["ruff"]["extend-exclude"])
        self.assertRegex("scripts/check_text.py", tool["mypy"]["exclude"][0])
        # Without tests, the first one comes, where the runner finds it.
        for language, name, first in (
            (
                "PowerShell",
                "tests/Shop.Tests.ps1",
                "tests/<Name>.Tests.ps1 with a Describe",
            ),
            (
                ".NET",
                "tests/Shop.Tests/UnitTest1.cs",
                "a test project, such as `dotnet new xunit -o tests/<Name>.Tests`",
            ),
            ("Blood", "src/shop_tests.blood", "<name>_tests.blood beside the code"),
        ):
            with self.subTest(language=language):
                self.root = self.temp / language.strip(".")
                (self.root / name).unlink()
                self.assertIn(
                    f"write a first test that can fail: {first}", self.setup_text()
                )

    def test_setup_new_languages_in_an_existing_check(self) -> None:
        files = OTHER_PROJECTS["PowerShell"] | OTHER_PROJECTS["Bicep"]
        check = "# pwsh scripts/check.ps1 [-Full]\nInvoke-Pester -CI\nbicep build main.bicep\n"
        self.write(files | {"scripts/check.ps1": check})
        text = self.setup_text()
        self.assertEqual(self.read("scripts/check.ps1"), check)
        self.assertFalse((self.root / "scripts/check").exists())
        self.assertEqual(self.read("scripts/check_text.py"), pipeline.TEXT)
        missing = text.partition("add to scripts/check.ps1 what it does not run yet:")[
            2
        ]
        for row in (
            '- linter (PowerShell): `pwsh -NoProfile -NonInteractive -Command "Invoke-ScriptAnalyzer',
            '- types and linter (Bicep): `bicep lint --pattern "**/*.bicep"`',
            "- whitespace: `python3 scripts/check_text.py whitespace`",
            "- links: `python3 scripts/check_text.py links`",
        ):
            self.assertIn(row, missing)
        self.assertNotIn("- tests", missing)
        # A check that runs them all lacks none, and an old script stays.
        self.write({"scripts/check_text.py": "# the project's own\n"})
        check += "Invoke-ScriptAnalyzer -EnableExit\nbicep lint --pattern x\n"
        check += "python3 scripts/check_text.py whitespace\npython3 scripts/check_text.py links\n"
        self.write({"scripts/check.ps1": check})
        text = self.setup_text()
        self.assertNotIn("what it does not run yet", text)
        self.assertEqual(self.read("scripts/check_text.py"), "# the project's own\n")
        # The checks of Blood by what they do, not by their store.
        self.root = self.temp / "blood"
        check = "#!/bin/sh\n# sh scripts/check.sh --full\nset -eu\nblood check\nblood test\n"
        self.write(OTHER_PROJECTS["Blood"] | {"scripts/check.sh": check})
        missing = self.setup_text().partition("what it does not run yet:")[2]
        self.assertIn("- linter: `blood --db .blood/lint lint`", missing)
        self.assertNotIn("- types", missing)
        self.assertNotIn("- tests", missing)

    def test_setup_new_languages_installs_nothing(self) -> None:
        log = self.temp / "called"
        tools = ("pwsh", "bicep", "hadolint", "shellcheck", "dotnet", "blood")
        fake = f'#!/bin/sh\necho "$0 $*" >> {log}\n'
        self.write({f"bin/{tool}": fake for tool in tools}, self.temp)
        files = {}
        for language in ("PowerShell", "Bicep", "Dockerfile", ".NET", "Blood"):
            files |= OTHER_PROJECTS[language]
        self.write(files | {"src/a.sh": "#!/bin/sh\n", "src/b.sh": "#!/bin/sh\n"})
        path = f"{self.temp / 'bin'}{os.pathsep}/usr/bin{os.pathsep}/bin"
        # The modules of this computer, such as those of a CI image, are not looked at.
        # SCAN is a copy of the scan's globals; the function reads its own.
        found = pipeline.SCAN["_find_tool"].__globals__
        no_modules = mock.patch.dict(found, {"_find_module": lambda _name: None})
        with (
            mock.patch.dict(os.environ, {"PATH": path, "PSModulePath": ""}),
            no_modules,
        ):
            text = self.setup_text()
        self.assertFalse(log.exists(), log.read_text() if log.exists() else "")
        for language in ("PowerShell", "Bicep", "Dockerfile", "Shell", ".NET", "Blood"):
            self.assertIn(f"({language})", " ".join(self.table()))
        # Only what is missing, with the way to get it.
        self.assertNotIn("install pwsh", text)
        self.assertIn(
            "install PSScriptAnalyzer, which the checks need: `pwsh -NoProfile -Command "
            "'Install-Module PSScriptAnalyzer",
            text,
        )
        self.assertIn("install Pester, which the checks need", text)
        self.assertNotIn("ICU", text)
        bare = self.temp / "bare"
        bare.mkdir()
        for name in ("git", "sh", "bash"):
            if found := shutil.which(name):
                (bare / name).symlink_to(found)
        (bare / "python3").symlink_to(sys.executable)
        with mock.patch.dict(os.environ, {"PATH": str(bare)}):
            text = self.setup_text()
        for tool in tools:
            self.assertIn(f"install {tool}, which the checks need: ", text)
        self.assertFalse(log.exists())
        self.cache.write_text("/usr/lib/libz.so.1\0", encoding="utf-8")
        text = self.setup_text()
        # Once for PowerShell, Bicep and .NET, before the packages.
        self.assertEqual(text.count("install the ICU library"), 1)
        self.assertIn(
            ". install the ICU library, without which .NET programs such as pwsh and "
            "bicep do not start: system package `libicuNN` on Ubuntu and Debian ",
            text,
        )

    def test_setup_new_languages_text_checks(self) -> None:
        self.write({"scripts/check_text.py": pipeline.TEXT})

        def check(job: str) -> tuple[int, str]:
            done = subprocess.run(
                [sys.executable, "-B", "scripts/check_text.py", job],
                cwd=self.root,
                capture_output=True,
                text=True,
            )
            return done.returncode, done.stdout + done.stderr

        for form in ("sha1", "sha256"):
            with self.subTest(form=form):
                shutil.rmtree(self.root / ".git", ignore_errors=True)
                self.git("init", "-q", f"--object-format={form}")
                self.write({"a.txt": "fine\n", "b.md": "a line  \nbreak\n"})
                self.git("add", "a.txt")
                self.assertEqual(check("whitespace"), (0, "no trailing whitespace\n"))
                self.git("add", "b.md")  # two spaces are no line break here
                code, text = check("whitespace")
                self.assertEqual(code, 1, text)
                self.assertIn("b.md:1: trailing whitespace.", text)
                self.write({".gitattributes": "b.md -whitespace\n"})
                self.assertEqual(check("whitespace")[0], 0)
                (self.root / ".gitattributes").unlink()
                self.write({"b.md": "fine\n\n"})
                self.assertIn("new blank line at EOF", check("whitespace")[1])
        here = {
            "docs/a.md": "# A\n",
            "docs/my page.md": "# Mine\n",
            "img.png": "",
            "node_modules/x/README.md": "[gone](gone.md)\n",
            "out/c.md": "[gone](gone.md)\n",
            ".gitignore": "out/\n",
        }
        self.write(here)
        readme = (
            "[a](docs/a.md) [top](/docs/a.md#part) ![i](img.png) [web](https://x.invalid)\n"
            "[mail](mailto:a@b.invalid) [here](#a) [space](docs/my%20page.md 'title')\n"
            "[angle](<docs/my page.md>) `[code](no.md)`\n"
            "```\n[fenced](no.md)\n```\n"
            "[gone](docs/b.md) <!-- link-check: ignore -->\n"
            "[ref]: docs/a.md\n"
        )
        self.write({"README.md": readme})
        self.assertEqual(check("links"), (0, "no broken links\n"))
        self.write({"docs/a.md": "[back](../README.md) [no](none.md)\n[r]: ../no.md\n"})
        code, text = check("links")
        self.assertEqual(code, 1, text)
        self.assertEqual(
            text,
            "docs/a.md:1: none.md is not there\ndocs/a.md:2: ../no.md is not there\n"
            "2 broken links\n",
        )
        self.assertEqual(check("other")[0], 2)

    def test_text_checks_without_git(self) -> None:
        self.write({"scripts/check_text.py": pipeline.TEXT, "README.md": "# Shop\n"})

        def check(job: str) -> tuple[int, str]:
            command = [sys.executable, "-B", "scripts/check_text.py", job]
            done = subprocess.run(
                command, cwd=self.root, capture_output=True, text=True
            )
            return done.returncode, done.stdout + done.stderr

        clean = ((0, "no trailing whitespace\n"), (0, "no broken links\n"))
        # What Git would not have: packages, builds and the folders in .gitignore.
        left_out = (".venv", "node_modules", "web/dist", "logs", "web/out", "a/deep")
        bad = "[gone](gone.md)  \n\n"
        self.write({f"{folder}/x/bad.md": bad for folder in left_out})
        self.write({".gitignore": "logs/\n/web/out/\na/deep/\n"})
        (self.root / "image.bin").write_bytes(b"\0 \n\n")
        (self.root / "windows.txt").write_bytes(b"one\r\ntwo\x0c\r\n")
        (self.root / "link.txt").symlink_to("node_modules/x/bad.md")
        self.write({"empty.txt": "", "line.txt": "no line end"})
        self.assertEqual((check("whitespace"), check("links")), clean)
        self.write({"web/b.md": "a \nb\t\r\nc\n", "web/out.md": "fine\n\n\n"})
        self.write({"out/c.md": "[gone](gone.md)\n", "last.txt": "no line end "})
        code, text = check("whitespace")
        self.assertEqual(code, 1, text)
        expected = [
            "last.txt:1: trailing whitespace.",
            "web/b.md:1: trailing whitespace.",
            "web/b.md:2: trailing whitespace.",
            "web/out.md:2: new blank line at EOF.",
        ]
        self.assertEqual(text.splitlines(), expected)
        # With Git, the same places.
        self.git("init", "-q")
        self.git("add", "web/b.md", "web/out.md", "last.txt")
        with_git = [x for x in check("whitespace")[1].splitlines() if x[0] != "+"]
        self.assertEqual(with_git, expected)
        shutil.rmtree(self.root / ".git")
        code, text = check("links")
        self.assertEqual(
            (code, text), (1, "out/c.md:1: gone.md is not there\n1 broken links\n")
        )
        # The exception that the check names works too.
        keep = "/web/* -whitespace\n*.txt text -whitespace\n"
        self.write({".gitattributes": keep})
        self.assertEqual(check("whitespace"), clean[0])
        # The files of a skill from elsewhere stay as they are.
        self.install({"SKILL.md": bad})
        self.assertEqual(check("whitespace"), clean[0])
        # A repository that Git cannot read is no folder without Git.
        self.write({".git": "gitdir: gone\n"})
        self.assertEqual((check("whitespace")[0], check("links")[0]), (1, 1))

    def test_declined_text_checks(self) -> None:
        check = sign_check(OTHER_SIGNS["Shell"]).replace(
            TEXT_SIGNS["whitespace check"], "in no file"
        )
        check = check.replace(
            "#!/bin/sh\n", "#!/bin/sh\n# sh scripts/check.sh --full\n"
        )
        self.write(OTHER_PROJECTS["Shell"] | {"scripts/check.sh": check})
        self.write({"ENVIRONMENT.md": "Not wanted: whitespace check, link check\n"})
        text = self.setup_text()
        self.assertFalse((self.root / "scripts/check_text.py").exists())
        self.assertNotIn("check_text.py", text)
        code, text = self.call("prove")
        self.assertEqual(code, 0, text)
        self.assertIn("not wanted   whitespace check\n", text)
        self.assertIn("not wanted   link check\n", text)
        # One of them, and a secret scan that the user does not want either.
        self.write({"scripts/check.sh": check.replace("cd ", ": gitleaks git\ncd ", 1)})
        self.write({"ENVIRONMENT.md": "Not wanted: link check, secret scan\n"})
        text = self.setup_text()
        self.assertIn("- whitespace: `python3 scripts/check_text.py whitespace`", text)
        self.assertNotIn("check_text.py links", text)
        code, text = self.call("prove")
        self.assertEqual(code, 1, text)
        self.assertIn("NOT STOPPED  whitespace check\n", text)
        self.assertIn("Not wanted: whitespace check\n", text)
        self.assertIn("not wanted   secret scan\n", text)

    def test_markdown_only(self) -> None:
        docs = {"README.md": "# Shop\n\nSee [the guide](docs/guide.md).\n"}
        docs["docs/guide.md"] = "# Guide\n\nBack to [the start](../README.md).\n"
        self.write(docs)
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "docs")
        text = self.setup_text()
        self.assertEqual(self.table(), TEXT_ROWS)
        self.assertEqual(self.read("scripts/check_text.py"), pipeline.TEXT)
        self.assertTrue((self.root / ".githooks/pre-push").is_file())
        self.assertNotIn("Name the language", text)
        # The real check of the text stops both mistakes.
        code, text = self.call("prove")
        self.assertEqual(code, 0, text)
        self.assertIn("stopped      whitespace check\n", text)
        self.assertIn("stopped      link check\n", text)
        self.assertIn("stops 2 of 2 mistakes", text)
        # Also before the first document.
        self.root = self.temp / "new"
        self.root.mkdir()
        self.assertEqual(self.call("setup")[0], 2)
        self.setup_text("--language", "Markdown")
        self.assertEqual(self.table(), TEXT_ROWS)

    def test_setup_documents_are_no_markdown(self) -> None:
        # What this setup asks a new repository for is no project of documents yet.
        rules = {"AGENTS.md": "# Rules\n", "ENVIRONMENT.md": "# Environment\n"}
        self.write(rules | {"TASKS.md": "# Tasks\n", ".prime/agent/a.md": "# A\n"})
        code, text = self.call("setup")
        self.assertEqual(code, 2, text)
        self.assertIn("Name the language that comes", text)
        self.assertFalse((self.root / "scripts").exists())

    def test_text_check_whitespace_crlf(self) -> None:
        self.write({"scripts/check_text.py": pipeline.TEXT})
        self.git("init", "-q")
        (self.root / "windows.txt").write_bytes(b"one\r\ntwo\r\n")
        self.git("add", "windows.txt")
        command = [sys.executable, "-B", "scripts/check_text.py", "whitespace"]
        done = subprocess.run(command, cwd=self.root, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout)
        (self.root / "windows.txt").write_bytes(b"one \r\ntwo\r\n")
        done = subprocess.run(command, cwd=self.root, capture_output=True, text=True)
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("windows.txt:1: trailing whitespace.", done.stdout)

    def test_text_checks_name_a_file_that_is_no_utf_8(self) -> None:
        self.write({"scripts/check_text.py": pipeline.TEXT})
        name = os.fsdecode(b"gr\xfcn.md")
        (self.root / name).write_bytes(b"gr\xfcn [gone](gone.md) \n")
        env = {**os.environ, "LC_ALL": "en_US.UTF-8", "PYTHONUTF8": "0"}
        for git in (False, True):
            if git:
                self.git("init", "-q")
                self.git("add", "-A")
            for job, said in (("whitespace", "trailing"), ("links", "gone.md is not")):
                with self.subTest(git=git, job=job):
                    command = [sys.executable, "-B", "scripts/check_text.py", job]
                    done = subprocess.run(
                        command, cwd=self.root, env=env, capture_output=True
                    )
                    text = (done.stdout + done.stderr).decode()
                    self.assertEqual(done.returncode, 1, text)
                    self.assertRegex(text, rf"(?m)^\S*gr\S+\.md\S*:1: {said}")

    def test_the_tools_leave_out_the_skills_from_elsewhere(self) -> None:
        packages = dict.fromkeys(["eslint", "prettier", "jest"], "1")
        manifest = {"package.json": json.dumps({"devDependencies": packages})}
        lock = {"package-lock.json": "{}", "src/a.ts": "export const a = 1;\n"}
        self.write(manifest | lock)
        text = self.setup_text()
        table = self.table()
        out = "--ignore-pattern .prime/"
        self.assertEqual(table["linter"][0], f"eslint --max-warnings 0 . {out}")
        self.assertEqual(table["format"][0], "prettier --check . '!**/.prime/**'")
        self.assertEqual(table["tests"][0], r"jest '^(?!(?:.*/)?\.prime/)'")
        kinds = {".prime/**": ["files", "unlisted", "unresolved"]}
        self.assertEqual(json.loads(self.read("knip.json")), {"ignoreIssues": kinds})
        self.assertIn(
            "!.prime", json.loads(self.read("biome.json"))["files"]["includes"]
        )
        self.assertNotIn(".prime to", text)
        # Only the root has the folder .prime.
        self.root = self.temp / "nested"
        nested = {f"web/{name}": text for name, text in (manifest | lock).items()}
        self.write(nested | {"web/biome.json": "{}\n"})
        text = self.setup_text()
        commands = self.commands()
        for command in ("eslint --max-warnings 0 .", "prettier --check .", "jest"):
            self.assertIn(command, commands)
        self.assertFalse((self.root / "web/knip.json").exists())
        self.assertNotIn("!.prime", text)

    def test_the_option_that_leaves_out_skills_replaces_no_setting(self) -> None:
        tools = "black>=1", "flake8>=1", "pylint>=1", "deptry>=1"
        project = f'[project]\nname = "shop"\ndependencies = {json.dumps(tools)}\n'
        # Settings of the same name that belong to other tools.
        project += '\n[tool.ruff]\nextend-exclude = ["old"]\nlint.ignore = ["S"]\n'
        lock = {"uv.lock": "version = 1\n", "app.py": "A = 1\n"}
        self.write(lock | {"pyproject.toml": project})
        self.assertNotIn("add .prime", self.setup_text())
        options = {
            "black --check .": r"--extend-exclude '/\.prime/'",
            "flake8 .": "--extend-exclude .prime",
            "pylint --recursive=y .": "--ignore .prime",
            "deptry .": r"--extend-exclude '\.prime/'",
        }
        commands = self.commands()
        for command, option in options.items():
            self.assertIn(f"{command} {option}", commands)
        self.root = self.temp / "settings"
        project += (
            "\n[tool.black]\ntarget-version = [\n  'py311'\n]\nextend-exclude = 'old'\n"
        )
        project += '\n[tool.deptry]\nextend_exclude = ["old"]\n'
        self.write(lock | {"pyproject.toml": project})
        self.write({".flake8": "[flake8]\nextend_exclude = old\n"})
        self.write({".pylintrc": "[MASTER]\nignore=CVS\n"})
        text = self.setup_text()
        commands = self.commands()
        for command in options:
            self.assertIn(command, commands)
        line = "add .prime, where skills from elsewhere are, to "
        for hint in (
            "`extend-exclude` of black",
            "`extend-exclude` of flake8",
            "`ignore` of pylint",
            "`extend_exclude` of deptry",
        ):
            self.assertEqual(text.count(line + hint), 1, hint)
        # With the folder in the settings there is nothing left to do.
        self.write({"pyproject.toml": project.replace("old", "(old|.prime)")})
        text = self.setup_text()
        self.assertNotIn("of black", text)
        self.assertNotIn("of deptry", text)

    def test_a_setting_that_replaces_the_default_of_pytest_and_pyright(self) -> None:
        """They leave out folders with a dot until the project names its own ones."""
        tools = 'dependencies = ["pytest", "pyright"]\n'
        project = f'[project]\nname = "shop"\n{tools}\n[tool.other]\nexclude = ["x"]\n'
        lock = {"uv.lock": "version = 1\n", "app.py": "A = 1\n"}
        line = 'add "**/.*" to `exclude` of pyright'
        pytest = "[tool.pytest.ini_options]\nnorecursedirs = "
        pyright = '[tool.pyright]\ntypeCheckingMode = "strict"\nexclude = '
        for number, (more, command, hint) in enumerate(
            (
                ("", "pytest", False),
                (f'{pytest}["build", "dist"]\n', "pytest --ignore .prime", False),
                (f'{pytest}[\n  "build",\n  ".*",\n]\n', "pytest", False),
                (f'{pyright}["build", "**/a"]\n', "pytest", True),
                (f'{pyright}["build", "**/.*"]\n', "pytest", False),
                (f'{pyright}["build"]\ninclude = ["shop"]\n', "pytest", False),
                (f'{pyright}["build"]\ninclude = ["."]\n', "pytest", True),
                (f'{pyright}["build", ".prime"]\n', "pytest", False),
            )
        ):
            with self.subTest(more=more):
                self.root = self.temp / f"case-{number}"
                self.write(lock | {"pyproject.toml": f"{project}\n{more}"})
                text = self.setup_text()
                self.assertIn(command, self.commands())
                self.assertEqual(line in text, hint, text)
        self.root = self.temp / "files"
        ini, own = "[pytest]\nnorecursedirs = build dist\n", '{"exclude": ["build"]}\n'
        self.write(lock | {"pyproject.toml": project, "pytest.ini": ini})
        self.write({"pyrightconfig.json": own})
        self.assertIn(line, self.setup_text())
        self.assertIn("pytest --ignore .prime", self.commands())

    def test_ruff_gets_a_line_for_each_installed_skill(self) -> None:
        """`ruff format .` would change them, and then they count as the project's own."""
        folder = ".prime/agent/skills/forms"
        project = '[project]\nname = "shop"\n\n[tool.ruff]\nextend-exclude = [%s]\n'
        files = {f"{folder}/run.py": "x=1\n", f"{folder}/SKILL.md": "Do.\n"}
        self.write({"uv.lock": "version = 1\n", "app.py": "A = 1\n"})
        self.write(files)
        self.record(files)
        line = f"add {folder} to `extend-exclude` of Ruff"
        for words, there in (
            ('"old"', True),
            (f'"{folder}-2"', True),
            (f'"{folder}"', False),
            ('".prime"', False),
            ('".prime/agent/skills/**"', False),
            # Tables of other tools and rules, which leave nothing out for Ruff.
            ('"old"]\n[tool.ty.src]\nexclude = [".prime/"', True),
            ('"old"]\n[tool.ruff.lint.per-file-ignores]\n".prime/**" = ["ALL"', True),
        ):
            with self.subTest(words=words):
                self.write({"pyproject.toml": project % words})
                self.assertEqual(line in self.setup_text(), there)
        # In a project with old code, before the step that formats it.
        self.root = self.temp / "old"
        self.write({"uv.lock": "version = 1\n", "app.py": "A=1\n", **files})
        self.write({"pyproject.toml": '[project]\nname = "shop"\n'})
        self.record(files)
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "old")
        text = self.setup_text()
        self.assertLess(text.index(line), text.index("format the old code once"))

    def test_settings_of_knip_and_biome_that_are_there_get_a_hint(self) -> None:
        knip = '"ignoreIssues": {".prime/**": ["files", "unlisted", "unresolved"]}'
        biome = '"files": {"includes": ["**", "!.prime"]}'
        lock = {"package-lock.json": "{}", "a.ts": "export const a = 1;\n"}
        self.write(lock | {"knip.config.ts": "export default {};\n"})
        # Biome only formats here.
        self.write({"biome.json": '{"linter": {"enabled": false}}\n'})
        data = {
            "scripts": {"lint": "standard"},
            "devDependencies": {"@biomejs/biome": "2"},
        }
        self.write({"package.json": json.dumps(data)})
        text = self.setup_text()
        self.assertIn(f"add to knip.config.ts: {knip}\n", text)
        self.assertIn(f"add to biome.json: {biome}\n", text)
        self.assertFalse((self.root / "knip.json").exists())
        self.root = self.temp / "package"
        self.write(lock | {"package.json": '{"knip": {"entry": ["a.ts"]}}'})
        self.assertIn(f'add to "knip" in package.json: {knip}\n', self.setup_text())
        self.assertFalse((self.root / "knip.json").exists())
        self.write({"package.json": '{"knip": {"ignore": [".prime/**"]}}'})
        self.assertNotIn('add to "knip"', self.setup_text())

    def test_playwright_without_a_folder_of_tests_leaves_out_skills(self) -> None:
        data = {"devDependencies": {"@playwright/test": "1"}}
        self.write({"package.json": json.dumps(data), "a.ts": "export const a = 1;\n"})
        config = "export default { retries: 0 };\n"
        for text, command in (
            (config, r"playwright test '^(?!(?:.*/)?\.prime/)'"),
            ('export default { testDir: "e2e" };\n', "playwright test"),
        ):
            with self.subTest(text):
                (self.root / "scripts/check").unlink(missing_ok=True)
                self.write({"playwright.config.ts": text})
                self.setup_text()
                self.assertEqual(self.table()["browser tests"][0], command)

    def test_an_older_row_without_the_option_is_not_missing(self) -> None:
        inner = {f"client/{name}": text for name, text in self.web.items()}
        outer = {"package.json": '{"type": "module"}', "package-lock.json": "{}"}
        self.write(inner | outer | {"src/server.ts": "export const a = 1;\n"})
        self.setup_text()
        check = self.read("scripts/check")
        old = check.replace(r" --exclude \".prime/**\"", "")
        old = old.replace(" --ignore-pattern .prime/", "")
        self.assertNotEqual(old, check)
        for text in (check, old):
            self.write({"scripts/check": text})
            self.assertNotIn("what it does not run yet", self.setup_text())

    def install(self, files: dict[str, str], folder: str = "skills/forms") -> list[str]:
        """Files of a skill from elsewhere, as project_sources.py keeps them."""
        files = {f".prime/agent/{folder}/{n}": text for n, text in files.items()}
        self.write(files)
        self.record(files)
        return list(files)

    def record(self, files: dict[str, str]) -> None:
        """The record of installed files with these contents."""
        hashes = {
            name: {"sha256": hashlib.sha256(text.encode()).hexdigest()}
            for name, text in files.items()
        }
        self.write({".prime/agent/project-sources.json": json.dumps({"files": hashes})})

    def programs(self, table: str = "") -> list[dict]:
        """The names in scripts/check with this table, and in scripts/check_text.py."""
        found = []
        for name, text in (
            ("check", pipeline.CHECK.replace("@CHECKS@", table)),
            ("check_text.py", pipeline.TEXT),
        ):
            file = self.root / "scripts" / name
            found.append({"__name__": name, "__file__": str(file)})
            exec(text, found[-1])  # our own template
        return found

    def assert_installed(self, names: list[str]) -> None:
        """Both files that setup writes see exactly these as installed and unchanged."""
        for program in self.programs():
            with self.subTest(program=program["__name__"]):
                self.assertEqual(program["installed"](), set(names))

    def test_installed_files_count_only_while_nobody_changed_them(self) -> None:
        texts = {"SKILL.md": "a\nb\n", "gone.md": "x\n", "changed.md": "x\n"}
        same, gone, changed = self.install(texts)
        self.assert_installed([same, gone, changed])
        (self.root / gone).unlink()
        self.write({changed: "y\n"})
        # Git can write the line ends of Windows.
        (self.root / same).write_bytes(b"a\r\nb\r\n")
        self.assert_installed([same])
        texts = {"a-0123456789ab.txt": "MIT License  \n\n"}
        self.assert_installed(self.install(texts, "licenses"))

    def test_the_record_hides_no_other_files(self) -> None:
        skills = ".prime/agent/skills"
        names = [
            "src/app.py",
            f"{skills}/../../../src/app.py",
            f"{skills}/linked.py",
            f"{skills}/linked/app.py",
            f"{skills}/no\0name.py",
        ]
        own = f"{skills}/own/run.py"
        self.write({"src/app.py": "x\n", own: ""})
        (self.root / skills / "linked.py").symlink_to(self.root / "src/app.py")
        (self.root / skills / "linked").symlink_to(self.root / "src")
        # What is no file has no content, and neither does an empty one.
        self.record(dict.fromkeys(names, "x\n") | {f"{skills}/own": "", own: ""})
        self.assert_installed([own])
        deep = '{"files": ' + "[" * 200_000 + "]" * 200_000 + "}"
        self.write({".prime/agent/project-sources.json": deep})
        self.assert_installed([])

    def test_text_check_leaves_the_license_of_a_skill_as_it_is(self) -> None:
        self.write({"scripts/check_text.py": pipeline.TEXT, "README.md": "# Shop\n"})
        self.git("init", "-q")
        texts = {"a-0123456789ab.txt": "MIT License  \n\n"}
        [name] = self.install(texts, "licenses")
        self.git("add", "-A")
        command = [sys.executable, "-B", "scripts/check_text.py", "whitespace"]
        options: dict = {"cwd": self.root, "capture_output": True, "text": True}
        done = subprocess.run(command, check=False, **options)
        self.assertEqual(done.stdout, "no trailing whitespace\n")
        self.assertEqual(done.returncode, 0)
        self.write({name: "MIT License, changed  \n\n"})
        self.git("add", "-A")
        done = subprocess.run(command, check=False, **options)
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn(f"{name}:1: trailing whitespace.", done.stdout)

    def test_text_check_leaves_installed_skills_as_they_are(self) -> None:
        self.write({"scripts/check_text.py": pipeline.TEXT, "README.md": "# Shop\n"})
        self.git("init", "-q")
        names = self.install({"SKILL.md": "See [it](gone.md).  \n", "a[1].md": "x  \n"})
        self.git("add", "-A")

        def check(job: str) -> tuple[int, str]:
            command = [sys.executable, "-B", "scripts/check_text.py", job]
            done = subprocess.run(
                command, cwd=self.root, capture_output=True, text=True
            )
            return done.returncode, done.stdout + done.stderr

        self.assertEqual(check("links"), (0, "no broken links\n"))
        self.assertEqual(check("whitespace"), (0, "no trailing whitespace\n"))
        # A changed one belongs to the project, and so does each file of its own.
        self.write({names[0]: "See [this](gone.md).  \n", "own.md": "[a](b.md)  \n"})
        self.git("add", "-A")
        code, text = check("links")
        self.assertEqual((code, text.count("is not there")), (1, 2), text)
        code, text = check("whitespace")
        self.assertEqual((code, text.count("trailing whitespace.")), (1, 2), text)
        self.assertNotIn("a[1].md", text)
        # The record names no other files, and a damaged one names none.
        same = {"sha256": hashlib.sha256(b"[a](b.md)  \n").hexdigest()}
        for record in ({"files": {"own.md": same}}, {"files": [1]}, []):
            self.write({".prime/agent/project-sources.json": json.dumps(record)})
            self.assertIn("own.md:1", check("links")[1])

    def test_check_leaves_installed_scripts_as_they_are(self) -> None:
        rows = [
            ("shell", "echo {*.sh}", "FAST"),
            ("lint", ".venv/bin/ruff check .", "FAST"),
            ("format", "ruff format --check .", "FAST"),
            ("other", "echo ruff", "FAST"),
        ]
        table = "".join(f'    ("{n}", {c!r}, {level}),\n' for n, c, level in rows)
        own = {"own.sh": "true\n", ".prime/agent/skills/mine/run.py": "x\n"}
        self.write(own)
        self.git("init", "-q")
        files = {"a[1].py": "x\n", "b.sh": "x\n", "ruff.toml": "x\n", "c.py": "x\n"}
        names = self.install(files)
        check = self.programs(table)[0]

        def words() -> list[list[str]]:
            return [check["expand"](command, "") for _, command, _ in rows]

        # The whole folder: Ruff would also read the settings there.
        out = ["--extend-exclude", ".prime/agent/skills/forms"]
        shell, lint, layout, other = words()
        self.assertEqual(shell, ["echo", "own.sh"])
        self.assertEqual(lint, [".venv/bin/ruff", "check", ".", *out])
        self.assertEqual(layout, ["ruff", "format", "--check", ".", *out])
        self.assertEqual(other, ["echo", "ruff"])
        (self.root / names[3]).unlink()
        self.assertEqual(words()[1][3:], out)
        # With another file in it, only the installed ones, each as a pattern.
        self.write({".prime/agent/skills/forms/own.py": "x\n"})
        out = ["--extend-exclude", ".prime/agent/skills/forms/a?1?.py"]
        self.assertEqual(words()[1][3:], out)
        self.write({name: "changed\n" for name in names})
        shell, lint, *_ = words()
        self.assertEqual(shell, ["echo", names[1], "own.sh"])
        self.assertEqual(lint, [".venv/bin/ruff", "check", "."])
        # The record names no files of the project.
        self.record(own)
        self.assertEqual(words()[0], ["echo", names[1], "own.sh"])

    def test_check_leaves_installed_scripts_out_without_git(self) -> None:
        names = self.install({"a.py": "x\n", "b.py": "x\n"})
        expand = self.programs()[0]["expand"]
        out = ["--extend-exclude", ".prime/agent/skills/forms"]
        self.assertEqual(expand("ruff check .", "")[3:], out)
        self.write({names[1]: "changed\n"})
        self.assertEqual(expand("ruff check .", "")[3:], [out[0], names[0]])

    def test_text_check_links_not_in_footnotes_and_code(self) -> None:
        self.write({"scripts/check_text.py": pipeline.TEXT})
        self.git("init", "-q")
        readme = (
            "# Shop\n\nA note.[^1]\n\n[^1]: Not a file, just words.\n\n"
            "    [indented](missing.md)\n\n~~~\n[fenced](missing.md)\n~~~\n\n"
            "- an item\n  [in a list](gone.md)\n"
        )
        self.write({"README.md": readme})
        command = [sys.executable, "-B", "scripts/check_text.py", "links"]
        done = subprocess.run(command, cwd=self.root, capture_output=True, text=True)
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertEqual(
            done.stdout, "README.md:14: gone.md is not there\n1 broken links\n"
        )


if __name__ == "__main__":
    unittest.main()
