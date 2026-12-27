"""Tests for start_serena.py; Serena itself is replaced by a small script."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parent / "start_serena.py"
FAKE = """#!/bin/sh
printf '%s\\n' "$@"
printf 'env %s\\n' "$SERENA_HOME" "$SERENA_USAGE_REPORTING"
printf 'uvx %s %s\\n' "$UVX" "$PROJECT_PROGRAMS"
"""


class StartSerenaTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home = self.base / "home"
        self.bin = self.base / "bin"
        self.project = self.home / "code/shop"
        for path in (self.home, self.bin, self.project):
            path.mkdir(parents=True)
        git = shutil.which("git")
        assert git is not None
        (self.bin / "git").symlink_to(git)
        self.data = self.home / ".local/share/prime-agent-serena/home"
        self.settings = self.data / "projects" / self.project.relative_to("/")

    def tools(self, *names):
        for name in names:
            (self.bin / name).write_text("#!/bin/sh\n")
            (self.bin / name).chmod(0o755)

    def files(self, *names):
        for name in names:
            path = self.project / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x\n")

    def run_script(self, *args, cwd=None):
        return subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPT), *args],
            cwd=cwd or self.project,
            env={"HOME": str(self.home), "PATH": str(self.bin), "LANG": "C.UTF-8"},
            capture_output=True,
            text=True,
            check=False,
        )

    def status(self, *args):
        done = self.run_script(*(args or ("--status",)))
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def start(self, cwd=None):
        base = self.data.parent
        (base / "venv/bin").mkdir(parents=True, exist_ok=True)
        (base / "venv/bin/serena").write_text(FAKE)
        (base / "venv/bin/serena").chmod(0o755)
        (base / "installed").touch()
        done = self.run_script(cwd=cwd)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.splitlines()

    def served(self):
        text = (self.settings / "project.local.yml").read_text()
        return json.loads(text.removeprefix("language_servers: "))

    def test_every_used_language_with_its_tools_is_served(self):
        self.tools("uv", "node", "npm")
        self.files("api/a.py", "api/b.py", "web/a.ts", "web/b.tsx", "web/c.js")
        out = self.start()
        self.assertEqual(self.served(), ["typescript", "python"])
        self.assertEqual(out[0], "start-mcp-server")
        self.assertEqual(out[out.index("--project") + 1], str(self.project))
        self.assertEqual(out[-3:-1], [f"env {self.data}", "env false"])
        config = (self.data / "serena_config.yml").read_text()
        self.assertIn(f'"{self.data}/projects$projectDir"', config)
        self.assertIn("web_dashboard: false", config)

    def test_a_language_without_its_tools_does_not_stop_the_others(self):
        self.tools("uv", "node")
        self.files("a.py", "b.ts", "c.go", "d.rs")
        out = self.status()
        self.assertIn("shop: python from the next start on", out)
        self.assertIn("typescript (not installed: npm)", out)
        self.assertIn("go (not installed: go, gopls)", out)
        self.assertIn("rust (not installed: rust-analyzer or rustup)", out)
        self.start()
        self.assertEqual(self.served(), ["python"])

    def test_languages_are_chosen_again_at_each_start(self):
        self.tools("uv", "node", "npm")
        self.start()
        self.assertFalse(self.settings.exists())
        self.files("a.py")
        self.start()
        self.assertEqual(self.served(), ["python"])
        # Serena has rewritten the file since; that must not be undone.
        (self.settings / "project.yml").write_text("rewritten: true\n")
        self.files("b.ts")
        self.start()
        self.assertEqual(sorted(self.served()), ["python", "typescript"])
        self.assertEqual(
            (self.settings / "project.yml").read_text(), "rewritten: true\n"
        )

    def test_pyright_asks_the_python_of_the_project_for_its_packages(self):
        self.tools("uv")
        self.files("a.py", ".venv/pyvenv.cfg", ".venv/bin/python3")
        (self.project / ".venv/bin/python3").chmod(0o755)
        own = str(self.project / ".venv/bin")
        none = "uvx  "
        self.assertEqual(self.start()[-1], none)  # without Git, it can be from anyone
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True)
        self.assertEqual(self.start()[-1], none)  # Serena uses `uv tool run` then
        self.tools("uvx")
        self.assertEqual(self.start()[-1], f"uvx {self.data / 'uvx'} {own}")
        # The real uvx puts the folder of its tool first and runs the command.
        tool = self.home / "tool"
        tool.mkdir()
        for path, text in (
            (
                self.bin / "uvx",
                f'echo "$@" | head -1; PATH={tool}:$PATH; shift 4; "$@"',
            ),
            (tool / "pyright-langserver", 'echo "$0 $1 ${PATH%%:*}"'),
        ):
            path.write_text(f"#!/bin/sh\n{text}\n")
            path.chmod(0o755)
        server = ["-p", "3.13", "--from", "pyright==1", "pyright-langserver", "--stdio"]
        done = subprocess.run(
            [str(self.data / "uvx"), *server],
            env={"PATH": f"{self.bin}:/usr/bin:/bin", "PROJECT_PROGRAMS": own},
            capture_output=True,
            text=True,
            check=True,
        )
        said = done.stdout.splitlines()
        self.assertTrue(said[0].startswith("-p 3.13 --from pyright==1 sh -c"), said)
        self.assertEqual(said[-1], f"{tool}/pyright-langserver --stdio {own}")
        # What came with the repository is not run just because it was opened.
        subprocess.run(["git", "add", ".venv/bin"], cwd=self.project, check=True)
        self.assertEqual(self.start()[-1], none)

    def test_a_repository_cannot_name_the_programs_that_serena_starts(self):
        self.files("a.py")
        self.start()
        config = self.data / "serena_config.yml"
        self.assertIn("\ntrusted_project_path_patterns: []\n", config.read_text())
        # Serena wrote its default there while an older version of this script ran.
        for own in ("- '**'\n", '- "**"\n'):
            config.write_text(f"a: 1\ntrusted_project_path_patterns:\n{own}\nb: 2\n")
            self.start()
            self.assertEqual(
                config.read_text(), "a: 1\ntrusted_project_path_patterns: []\n\nb: 2\n"
            )
        # A choice of the user stays.
        for own in ("", "- '**'\n"):
            chosen = f"trusted_project_path_patterns:\n{own}- /home/me/code/**\n"
            config.write_text(chosen)
            self.start()
            self.assertEqual(config.read_text(), chosen)

    def test_a_framework_replaces_typescript(self):
        self.tools("node", "npm")
        self.files("a.vue", "b.ts", "c.ts")
        self.assertIn("shop: vue from", self.status())

    def test_few_ignored_and_foreign_files_do_not_count(self):
        self.tools("uv", "node", "npm")
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True)
        self.files(".gitignore", *(f"m{n}.py" for n in range(30)), "docs/theme.js")
        (self.project / ".gitignore").write_text("out/\n")
        self.files(*(f"out/{n}.ts" for n in range(9)))
        self.files(*(f"vendor/{n}.ts" for n in range(9)))
        out = self.status()
        self.assertIn("shop: python from", out)
        self.assertIn("typescript (only 1 of 31 code files)", out)

    def test_a_language_can_be_switched_off_and_on(self):
        self.tools("uv", "node", "npm")
        self.files("a.py", "b.ts")
        out = self.status("--without", "typescript")
        self.assertIn("typescript (switched off with --without)", out)
        self.start()
        self.assertEqual(self.served(), ["python"])
        self.assertNotIn("left out", self.status("--with", "typescript"))

    def test_the_whole_repository_is_the_project(self):
        self.tools("uv")
        subprocess.run(["git", "init", "-q"], cwd=self.project, check=True)
        self.files("a.py", "deep/down/b.py")
        out = self.start(self.project / "deep/down")
        self.assertEqual(out[out.index("--project") + 1], str(self.project))

    def test_a_home_folder_is_not_a_project(self):
        self.tools("uv")
        self.files("a.py")
        for folder in (self.home, self.base):
            self.assertNotIn("--project", self.start(folder))
        self.assertIn("No project", self.run_script("--status", cwd=self.home).stdout)

    def test_the_settings_of_a_project_are_kept(self):
        self.tools("uv")
        self.files("a.py", ".serena/project.yml")
        self.start()
        self.assertFalse(self.settings.exists())
        self.assertIn("its own .serena/project.yml", self.status())

    def test_other_languages_are_left_to_serena(self):
        self.files("a.ex")
        self.assertIn("Serena looks for others itself", self.status())
        self.settings.mkdir(parents=True)
        (self.settings / "project.yml").write_text("language_servers: []\n")
        self.start()
        self.assertFalse((self.settings / "project.yml").exists())

    def test_a_missing_installation_is_explained(self):
        done = self.run_script()
        self.assertEqual(done.returncode, 1)
        self.assertIn("Serena is not installed", done.stderr)
        self.assertEqual(os.listdir(self.home), ["code"])


if __name__ == "__main__":
    unittest.main()
