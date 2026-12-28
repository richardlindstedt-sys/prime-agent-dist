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


def sign_check(signs: dict[str, str], full: tuple[str, ...] = ()) -> str:
    """A check that notices these texts, and those named in `full` only with --full."""
    lines = ["#!/bin/sh", 'cd "$(dirname "$0")/.."']
    for kind, text in signs.items():
        only = '[ "$1" = --full ] && ' if kind in full else ""
        search = f"grep -rnF --exclude-dir=scripts --exclude-dir=.git -- '{text}' ."
        lines.append(f"{only}{search} && exit 1")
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
        handler = signal.getsignal(signal.SIGTERM)
        os.chdir(root or self.root)
        try:
            with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                code = pipeline.main(list(args))
        finally:
            os.chdir(old)
            signal.signal(signal.SIGTERM, handler)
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
        return self.call("prove", root=root)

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
                count = len(SIGNS[language])
                self.assertIn(f"stops {count} of {count} mistakes", text)
                self.assertEqual(state(root), before)

    def test_it_names_the_one_mistake_that_gets_through(self) -> None:
        hints = {
            (JS, "types"): "tsc -b",
            (JS, "strict types"): '"strict": true',
            (JS, "linter"): "--deny-warnings",
            (JS, "swallowed errors"): "noEmptyBlockStatements",
            (JS, "unawaited promises"): "--type-aware",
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
        self.assertEqual(text.count("NOT STOPPED"), 10)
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
        check = sign_check(SIGNS[JS]).replace("' .", "' src/*.ts")
        self.write({"scripts/check": check})
        code, text = self.prove()
        self.assertEqual(code, 0, text)
        self.assertNotIn("but not in", text)

    def test_a_folder_that_the_project_leaves_out(self) -> None:
        more = {f"legacy/{n}.ts": "export const one = 1;\n" for n in range(5)}
        more |= {"server/index.ts": "export const one = 1;\n"}
        self.write(PROJECTS[JS] | more)
        # The check leaves out server/, which has the fewest files.
        check = sign_check(SIGNS[JS]).replace("' .", "' src legacy")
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
        self.write({"scripts/check": check.replace("' src legacy", "' src")})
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
        fake += 'case "$*" in *" ls "*project=pipeline-*) echo "$1-1 $1-2";; esac\n'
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
        self.assertTrue(project.startswith("pipeline-"))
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
            ],
        )
        self.assertIn(
            "note: remove what the check started yourself: volume volume-1", text
        )

    def test_a_copy_that_stays_is_named(self) -> None:
        self.write(PROJECTS[JS] | {"scripts/check": sign_check(SIGNS[JS])})
        with mock.patch.object(pipeline.tempfile.TemporaryDirectory, "cleanup"):
            code, text = self.prove()
        self.assertEqual(code, 0, text)
        copy = re.search(r"note: the copy in (\S+) is still there", text)
        self.assertIsNotNone(copy, text)
        shutil.rmtree(copy[1], ignore_errors=True)  # type: ignore[index]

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

    def test_a_tool_that_only_prints(self) -> None:
        for output, code in (("", 0), ("shop.go", 1)):
            with self.subTest(output=output):
                fake = f"#!/bin/sh\nprintf '{output}'\n"
                self.write({"node_modules/.bin/gofmt": fake})
                self.assertEqual(self.check('"format", "gofmt -l .", FAST')[0], code)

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
        self.assertEqual((code, text), (2, "usage: scripts/check [--full]\n"))

    def test_a_check_in_a_folder_has_its_tools_and_ci(self) -> None:
        text = self.check('"one", "where \'a b\'", FAST, "app"')[1]
        self.assertIn("\n1 app a b\n", text)

    def test_the_end_of_the_check_stops_its_tools(self) -> None:
        slow = "#!/bin/sh\ntrap 'echo > ../stopped; exit' TERM\necho > ../started\n"
        slow += "for i in 1 2 3 4 5 6 7 8 9; do sleep 0.2; done\n"
        self.write({"node_modules/.bin/slow": slow})
        rows = '    ("one", "slow", FAST),\n'
        self.write({"scripts/check": pipeline.CHECK.replace("@CHECKS@", rows)})
        for name, code in (("SIGINT", 130), ("SIGTERM", 143)):
            with self.subTest(signal=name):
                process = subprocess.Popen([str(self.root / "scripts/check")])
                started, stopped = self.temp / "started", self.temp / "stopped"
                while not started.exists():
                    time.sleep(0.01)
                process.send_signal(getattr(signal, name))
                self.assertEqual(process.wait(10), code)
                for _ in range(100):
                    if stopped.exists():
                        break
                    time.sleep(0.02)
                stopped.unlink()
                started.unlink()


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
            table["format and linter"], ("biome ci --error-on-warnings .", "fast")
        )
        self.assertEqual(table["tests"], ('vitest run --exclude "e2e/**"', "fast"))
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
        biome = json.loads(self.read("biome.json"))
        rules = biome["linter"]["rules"]
        self.assertEqual(rules["preset"], "recommended")
        self.assertEqual(rules["nursery"]["noMisusedPromises"], "error")
        self.assertEqual(rules["suspicious"]["noEmptyBlockStatements"], "error")
        self.assertEqual(rules["suspicious"]["useExpect"], "error")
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
            "npm install -D --ignore-scripts knip @biomejs/biome @types/node vitest",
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
        for _ in range(2):  # the second time, biome.json is there
            text = self.setup_text()
            self.assertIn("oxlint-tsgolint", text)
            self.assertIn('add to .oxlintrc.json: "no-empty": "error"', text)
            self.assertNotIn("add to biome.json", text)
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
            "`node_modules/.bin/prettier --write .` corrects the format", text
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
        self.assertIn("- format and linter: `biome ci", text)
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
            + ["deptry . --ignore DEP002,DEP003", "uv lock --check"],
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
                "poetry run black --check .",
                "poetry run flake8 .",
                "poetry run pyright",
                "poetry run python -m unittest discover -s tests",
                "poetry run deptry . --ignore DEP002,DEP003",
                "poetry check --lock",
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
            },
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
        self.assertEqual({row[2] for row in table.values()}, {"frontend", "backend"})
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
        self.assertEqual(self.table(), {})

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
            '`node_modules/.bin/eslint --suppress-all .` after each rule at "warn" is '
            'set to "error"',
            text,
        )
        # What it asks for comes before the check that needs it.
        self.assertLess(
            text.index('add to package.json: "engines"'), text.index("--worktree")
        )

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
        package = {"devDependencies": {"jest": "30"}}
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
            ({"test": "jest --watch"}, {"jest": "30"}, "tests", "jest"),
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
        self.assertEqual(self.table()["types"][0], "ty check --error-on-warning")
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
        self.assertEqual(table["tests"][0], 'vitest run --exclude "tests/e2e/**"')
        # Two linters can look for different mistakes.
        commands = self.commands()
        self.assertIn("oxlint --type-aware --deny-warnings", commands)
        self.assertIn("eslint --max-warnings 0 .", commands)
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
        check = sign_check(SIGNS[JS]).replace("' .", "' client")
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


if __name__ == "__main__":
    unittest.main()
