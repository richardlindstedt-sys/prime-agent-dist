"""Tests for start_serena.py; Serena itself is replaced by a small script."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

SCRIPT = Path(__file__).resolve().parent / "start_serena.py"
SPEC = importlib.util.spec_from_file_location("start_serena", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
START = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(START)
FAKE = """#!/bin/sh
printf '%s\\n' "$@"
printf 'pwsh %s %s\\n' "$POWERSHELL_TELEMETRY_OPTOUT" "$POWERSHELL_UPDATECHECK"
printf 'env %s\\n' "$SERENA_HOME" "$SERENA_USAGE_REPORTING"
printf 'uvx %s %s\\n' "$UVX" "$PROJECT_PROGRAMS"
"""
# Says what Serena finds in its temporary folder, and waits with FAKE_WAIT.
TEMP_FAKE = f"""#!{sys.executable}
import fcntl, json, os, sys
folder = os.environ["TMPDIR"]
info = os.lstat(folder)
lock = os.open(os.path.join(folder, "lock"), os.O_RDONLY)
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    locked = False
except BlockingIOError:
    locked = True
print(json.dumps(dict(folder=folder, mode=info.st_mode, uid=info.st_uid,
                      names=sorted(os.listdir(folder)), locked=locked)), flush=True)
if os.environ.get("FAKE_WAIT"):
    sys.stdin.read()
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
        # Setup installed the pinned language servers.
        self.marks = {
            name: self.data / "language_servers/static" / folder / START.PINNED_MARK
            for name, folder in START.PINNED.items()
        }
        node = START.PYRIGHT_NODE.relative_to(START.STATIC)
        self.marks["node"] = (
            self.data / "language_servers/static" / node / START.PINNED_MARK
        )
        for mark in self.marks.values():
            mark.parent.mkdir(parents=True)
            mark.touch()
        # Short, as in most homes; the temporary folders of the gate are deep.
        self.tmp = Path(tempfile.mkdtemp(dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.tmp)

    def tools(self, *names):
        for name in names:
            (self.bin / name).write_text("#!/bin/sh\n")
            (self.bin / name).chmod(0o755)

    def files(self, *names):
        for name in names:
            path = self.project / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x\n")

    def environment(self, **more):
        return {
            "HOME": str(self.home),
            "PATH": str(self.bin),
            "LANG": "C.UTF-8",
            "TMPDIR": str(self.tmp),
            **more,
        }

    def run_script(self, *args, cwd=None, **more):
        return subprocess.run(
            [sys.executable, "-I", "-B", str(SCRIPT), *args],
            cwd=cwd or self.project,
            env=self.environment(**more),
            capture_output=True,
            text=True,
            check=False,
        )

    def status(self, *args):
        done = self.run_script(*(args or ("--status",)))
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def install(self, fake=FAKE):
        base = self.data.parent
        (base / "venv/bin").mkdir(parents=True, exist_ok=True)
        (base / "venv/bin/serena").write_text(fake)
        (base / "venv/bin/serena").chmod(0o755)
        (base / "installed").touch()

    def start(self, cwd=None, fake=FAKE, **more):
        self.install(fake)
        done = self.run_script(cwd=cwd, **more)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.splitlines()

    def served(self):
        text = (self.settings / "project.local.yml").read_text()
        for line in text.splitlines():
            if line.startswith("language_servers: "):
                return json.loads(line.removeprefix("language_servers: "))
        raise AssertionError(f"no language_servers in {text!r}")

    def test_every_used_language_with_its_tools_is_served(self):
        self.tools("node", "npm")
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
        self.tools("pwsh")
        self.files("a.ps1", "b.ts", "c.go", "d.rs")
        out = self.status()
        self.assertIn("shop: powershell from the next start on", out)
        self.assertIn("typescript (not installed: node, npm)", out)
        self.assertIn("go (not installed: go, gopls)", out)
        self.assertIn("rust (not installed: rust-analyzer or rustup)", out)
        self.start()
        self.assertEqual(self.served(), ["powershell"])

    def test_shell_scripts_and_powershell_are_served_before_a_build(self):
        self.tools("node")
        self.files("a.sh", "b.bash", "c.sh", "d.ps1", "e.psm1", "f.psd1")
        self.git("init", "-q")
        out = self.status()
        self.assertIn("bash (not installed: npm)", out)
        self.assertIn("powershell (not installed: pwsh)", out)
        self.tools("npm", "pwsh")
        self.status("--trust", "no")  # their servers run nothing of the project
        out = self.start()
        self.assertEqual(sorted(self.served()), ["bash", "powershell"])
        # pwsh sends usage data and looks for updates unless told not to.
        self.assertIn("pwsh 1 Off", out)
        out = self.status("--without", "powershell")
        self.assertIn("powershell (switched off with --without)", out)

    def test_a_server_without_its_pinned_installation_is_left_out(self):
        self.tools("node", "npm", "pwsh")
        self.files("a.sh", "b.sh", "c.sh", "d.ps1", "e.ps1", "f.ts", "g.ts", "h.ts")
        self.files("i.py", "j.py", "k.py")
        for mark in self.marks.values():
            mark.unlink()
        out = self.status()
        # Serena would install the newest versions itself, unpinned.
        for name in ("bash", "powershell", "typescript", "python"):
            self.assertIn(f"{name} ({START.NOT_PINNED})", out)
        self.start()
        self.assertEqual(self.served(), [])
        self.marks["bash"].touch()
        self.marks["python"].touch()  # Pyright, but not its Node.js
        self.start()
        self.assertEqual(self.served(), ["bash"])
        self.marks["node"].touch()
        self.start()
        self.assertEqual(sorted(self.served()), ["bash", "python"])

    def started(self, **more):
        return json.loads(self.start(fake=TEMP_FAKE, **more)[0])

    def assert_private(self, said, parent):
        folder = Path(said["folder"])
        self.assertEqual(folder.parent, parent)
        self.assertTrue(folder.name.startswith("prime-agent-serena-"))
        self.assertLessEqual(len(said["folder"]), 48)
        self.assertTrue(stat.S_ISDIR(said["mode"]))
        self.assertEqual(stat.S_IMODE(said["mode"]), 0o700)
        self.assertEqual(said["uid"], os.getuid())
        self.assertEqual(said["names"], ["lock"])
        self.assertTrue(said["locked"])  # while Serena runs

    def test_serena_gets_a_short_private_temporary_folder(self):
        # A file of that name makes Serena's PowerShell fail at once, as a folder of
        # another user does that it cannot write to; a test cannot make that one.
        (self.tmp / "solidlsp_pses").write_text("someone else's\n")
        said = self.started()
        self.assert_private(said, self.tmp)
        self.assertTrue((self.tmp / "solidlsp_pses").is_file())

    def test_a_deep_temporary_folder_falls_back_to_tmp(self):
        deep = self.tmp / "a-folder-with-a-long-name"
        deep.mkdir()
        said = self.started(TMPDIR=str(deep))
        self.addCleanup(shutil.rmtree, said["folder"], ignore_errors=True)
        self.assert_private(said, Path("/tmp"))

    def test_only_folders_of_ended_servers_are_removed(self):
        self.install(TEMP_FAKE)
        running = subprocess.Popen(
            [sys.executable, "-I", "-B", str(SCRIPT)],
            cwd=self.project,
            env=self.environment(FAKE_WAIT="1"),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(running.wait)
        self.addCleanup(running.stdout.close)
        self.addCleanup(running.stdin.close)
        alive = Path(json.loads(running.stdout.readline())["folder"])
        ended = Path(self.started()["folder"])
        # A start between mkdtemp and its lock, things that only look like ours, and
        # a folder that is not ours.
        other = self.base / "other"
        (other / "lock").parent.mkdir()
        (other / "lock").touch()
        kept = {
            "prime-agent-serena-starting": None,
            "prime-agent-serena-link": other,
            "prime-agent-serena-file": "file",
            "prime-agent-serena-linked-lock": other / "lock",
            "elsewhere": "lock",
        }
        for name, what in kept.items():
            path = self.tmp / name
            if what is None:
                path.mkdir()
            elif what == "file":
                path.write_text("x")
            elif what == "lock":
                path.mkdir()
                (path / "lock").touch()
            elif what.is_dir():
                path.symlink_to(what)
            else:
                path.mkdir()
                (path / "lock").symlink_to(what)
        newest = Path(self.started()["folder"])
        names = sorted(path.name for path in self.tmp.iterdir())
        self.assertEqual(names, sorted([alive.name, newest.name, *kept]))
        self.assertTrue((other / "lock").is_file())
        running.stdin.close()
        running.wait()
        self.started()
        self.assertFalse(alive.exists())
        self.assertFalse(ended.exists())

    def test_powershell_waits_for_trust_when_the_project_names_analyzer_rules(self):
        self.tools("pwsh")
        self.files("a.ps1", "b.ps1", "tools/PSScriptAnalyzerSettings.psd1")
        self.assertIn("shop: powershell from", self.status())  # only its top folder
        self.files("PSScriptAnalyzerSettings.psd1")
        out = self.status()
        self.assertIn("powershell (its PSScriptAnalyzerSettings.psd1 can load", out)
        self.assertIn("PowerShell comes with `--trust yes`, when the user", out)
        no = "powershell (can run code of the project, which the user does not trust)"
        self.assertIn(no, self.status("--trust", "no"))
        self.assertIn("shop: powershell from", self.status("--trust", "yes"))

    def test_powershell_analyzer_runs_in_an_empty_private_folder(self):
        self.tools("pwsh")
        # The fake pwsh reports where the shim starts it.
        (self.bin / "pwsh").write_text("#!/bin/sh\npwd\n")
        self.files("a.ps1", "b.ps1", "c.ps1")
        fake = f"""#!{sys.executable}
import json, os, sys
print(json.dumps(dict(args=sys.argv[1:], path=os.environ["PATH"])))
"""
        self.status("--trust", "yes")
        out = json.loads(self.start(fake=fake)[0])
        self.assertEqual(sorted(self.served()), ["powershell"])
        folder = self.data / "powershell-cwd"
        info = os.lstat(folder)
        self.assertTrue(stat.S_ISDIR(info.st_mode))
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o700)
        self.assertEqual(info.st_uid, os.getuid())
        self.assertEqual(list(folder.iterdir()), [])
        self.assertNotEqual(folder, self.project)
        self.assertNotIn(self.project, folder.parents)
        config = (self.data / "serena_config.yml").read_text()
        self.assertIn(
            "ls_specific_settings:\n"
            "  powershell:\n"
            "    initializationOptions:\n"
            f'      initialWorkingDirectory: "{folder}"\n',
            config,
        )
        # PSScriptAnalyzer's runspace starts in the process's working directory, which
        # SolidLSP sets to the project: the pwsh on PATH changes there first.
        shim_dir = Path(out["path"].split(os.pathsep)[0])
        shim = shim_dir / "pwsh"
        self.assertEqual(shim_dir.name, "bin")
        self.assertTrue(shim_dir.parent.name.startswith(START.TEMPORARY))
        self.assertTrue(os.access(shim, os.X_OK))
        self.assertEqual(
            subprocess.run(
                [str(shim)],
                cwd=self.project,
                env=self.environment(),
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip(),
            str(folder),
        )
        self.assertFalse((self.project / "PSScriptAnalyzerSettings.psd1").exists())

    def test_trusted_project_rules_run_in_the_project_folder(self):
        self.tools("pwsh")
        (self.bin / "pwsh").write_text("#!/bin/sh\npwd\n")
        self.files("a.ps1", "b.ps1", "c.ps1", "PSScriptAnalyzerSettings.psd1")
        self.status("--trust", "yes")
        fake = f"""#!{sys.executable}
import json, os, sys
print(json.dumps(dict(path=os.environ["PATH"])))
"""
        out = json.loads(self.start(fake=fake)[0])
        folder = self.data / "powershell-cwd"
        self.assertEqual(list(folder.iterdir()), [])
        config = (self.data / "serena_config.yml").read_text()
        self.assertIn(
            "ls_specific_settings:\n"
            "  powershell:\n"
            "    initializationOptions:\n"
            f'      initialWorkingDirectory: "{folder}"\n',
            config,
        )
        local = (self.settings / "project.local.yml").read_text()
        self.assertIn('language_servers: ["powershell"]', local)
        # Project-level ls_specific_settings is ignored under the empty
        # trusted_project_path_patterns; the shim sets the working directory.
        self.assertNotIn("ls_specific_settings", local)
        # The shim is per start, inside the private temporary folder.
        shim_dir = Path(out["path"].split(os.pathsep)[0])
        self.assertEqual(shim_dir.name, "bin")
        self.assertTrue(shim_dir.parent.name.startswith(START.TEMPORARY))
        shim = shim_dir / "pwsh"
        self.assertEqual(
            subprocess.run(
                [str(shim)],
                cwd=self.project,
                env=self.environment(),
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip(),
            str(self.project),
        )

    def test_two_projects_keep_separate_powershell_workdirs(self):
        self.tools("pwsh")
        (self.bin / "pwsh").write_text("#!/bin/sh\npwd\n")
        self.files("a.ps1", "b.ps1", "c.ps1", "PSScriptAnalyzerSettings.psd1")
        self.status("--trust", "yes")
        fake = f"""#!{sys.executable}
import json, os, sys
print(json.dumps(dict(path=os.environ["PATH"])), flush=True)
sys.stdin.read()
"""
        self.install(fake)
        other = self.home / "code/other"
        other.mkdir()
        (other / "x.ps1").write_text("x\n")
        processes = []
        try:
            for cwd in (self.project, other):
                process = subprocess.Popen(
                    [sys.executable, "-I", "-B", str(SCRIPT)],
                    cwd=cwd,
                    env=self.environment(),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    text=True,
                )
                processes.append(process)
            first = json.loads(processes[0].stdout.readline())
            second = json.loads(processes[1].stdout.readline())
            first_shim = Path(first["path"].split(os.pathsep)[0]) / "pwsh"
            second_shim = Path(second["path"].split(os.pathsep)[0]) / "pwsh"
            self.assertNotEqual(first_shim, second_shim)
            self.assertEqual(
                subprocess.run(
                    [str(first_shim)],
                    cwd=self.project,
                    env=self.environment(),
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip(),
                str(self.project),
            )
            self.assertEqual(
                subprocess.run(
                    [str(second_shim)],
                    cwd=self.project,
                    env=self.environment(),
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip(),
                str(self.data / "powershell-cwd"),
            )
        finally:
            for process in processes:
                process.stdin.close()
                process.wait()
                process.stdout.close()

    def test_powershell_workdir_is_computed_once_for_configure_and_shim(self):
        self.files("a.ps1", "PSScriptAnalyzerSettings.psd1")
        self.install()
        self.settings.mkdir(parents=True, exist_ok=True)
        trust = self.settings / "trusted"
        trust.write_text("no\n")
        static = self.data / "language_servers/static"
        pyright_node = static / "PyrightServer/node"
        pyright = (
            static / START.PINNED["python"] / "node_modules/.bin/pyright-langserver"
        )
        original = START.configure
        seen = {}

        def configure_then_untrust(root):
            workdir = original(root)
            seen["returned"] = workdir
            trust.write_text("no\n")
            return workdir

        shim = mock.MagicMock(return_value=None)
        with (
            mock.patch.multiple(
                START,
                BASE=self.data.parent,
                DATA=self.data,
                STATIC=static,
                PYRIGHT=pyright,
                PYRIGHT_NODE=pyright_node,
                find_project=lambda folder: self.project,
                private_temp=lambda: str(self.tmp),
                _powershell_shim=shim,
                configure=configure_then_untrust,
            ),
            mock.patch.object(START.os, "execve", return_value=None),
        ):
            self.assertEqual(original(self.project), self.data / "powershell-cwd")
            trust.write_text("yes\n")
            START.main([])
        self.assertEqual(seen["returned"], self.project)
        self.assertEqual(shim.call_args.args[0], self.project)

    def test_analyzer_rule_lookup_survives_oserror(self):
        # An unreadable project folder is treated as if it names the rules.
        self.assertTrue(START._names_rules(self.base / "missing"))
        file = self.base / "file"
        file.write_text("x\n")
        self.assertTrue(START._names_rules(file))
        with mock.patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
            self.assertTrue(START._names_rules(self.project))
        self.assertFalse(START._names_rules(self.project))
        self.files("PSScriptAnalyzerSettings.psd1")
        self.assertTrue(START._names_rules(self.project))

    def test_the_powershell_folder_is_emptied_and_never_a_link(self):
        self.files("a.py")
        folder = self.data / "powershell-cwd"
        folder.mkdir(parents=True)
        (folder / "PSScriptAnalyzerSettings.psd1").write_text("x\n")
        (folder / "sub").mkdir()
        (folder / "sub/x").write_text("x\n")
        folder.chmod(0o755)
        self.start()
        self.assertEqual(stat.S_IMODE(os.lstat(folder).st_mode), 0o700)
        self.assertEqual(list(folder.iterdir()), [])
        # A link in its place is replaced, and its target stays untouched.
        other = self.base / "other"
        other.mkdir()
        (other / "keep").write_text("x\n")
        shutil.rmtree(folder)
        folder.symlink_to(other)
        self.start()
        self.assertTrue(folder.is_dir() and not folder.is_symlink())
        self.assertEqual(stat.S_IMODE(os.lstat(folder).st_mode), 0o700)
        self.assertEqual(list(folder.iterdir()), [])
        self.assertEqual((other / "keep").read_text(), "x\n")

    def test_existing_config_keys_and_settings_are_kept(self):
        self.files("a.py")
        config = self.data / "serena_config.yml"
        config.write_text(
            "custom_key: keep\n"
            "ls_specific_settings:\n"
            "  python:\n"
            "    python_path: /opt/python\n"
            "  powershell:\n"
            "    pses_version: 4.4.0\n"
            "    initializationOptions:\n"
            "      useLanguageServer: true\n"
            "      initialWorkingDirectory: /old/place\n"
            "other_key: 2\n"
        )
        self.start()
        text = config.read_text()
        folder = self.data / "powershell-cwd"
        for kept in (
            "custom_key: keep\n",
            "  python:\n    python_path: /opt/python\n",
            "    pses_version: 4.4.0\n",
            "      useLanguageServer: true\n",
            "other_key: 2\n",
        ):
            self.assertIn(kept, text)
        self.assertEqual(text.count("ls_specific_settings:"), 1)
        self.assertEqual(text.count("initialWorkingDirectory:"), 1)
        self.assertIn(f'      initialWorkingDirectory: "{folder}"\n', text)
        self.assertNotIn("/old/place", text)
        self.start()
        self.assertEqual(config.read_text(), text)
        # A flow-style empty mapping becomes the block.
        config.write_text("a: 1\nls_specific_settings: {}\nb: 2\n")
        self.start()
        self.assertEqual(
            config.read_text(),
            "a: 1\n"
            "ls_specific_settings:\n"
            "  powershell:\n"
            "    initializationOptions:\n"
            f'      initialWorkingDirectory: "{folder}"\n'
            "b: 2\n",
        )

    def test_languages_are_chosen_again_at_each_start(self):
        self.tools("node", "npm")
        self.start()
        self.assertEqual(self.served(), [])
        (self.settings / "project.yml").unlink()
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

    def test_serena_runs_the_pinned_pyright_with_the_python_of_the_project(self):
        # Without node on PATH: Pyright has the pinned node of setup.
        self.files("a.py", ".venv/pyvenv.cfg", ".venv/bin/python3")
        (self.project / ".venv/bin/python3").chmod(0o755)
        own = str(self.project / ".venv/bin")
        uvx = f"uvx {self.data / 'uvx'} "
        # Without Git, and from before `git init`, it can be from anyone.
        self.assertEqual(self.start()[-1], uvx)
        self.git("init", "-q")
        self.assertEqual(self.start()[-1], uvx)
        not_used = "Pyright does not use the packages in .venv: only one that was made"
        self.assertIn(not_used, self.status())
        self.status("--trust", "yes")
        self.assertEqual(self.start()[-1], uvx + own)
        (self.settings / "trusted").unlink()
        self.files(".venv/.lock")  # an installation since then, made in another place
        (self.project / ".venv/bin/activate").write_text("VIRTUAL_ENV='/else/.venv'\n")
        self.assertEqual(self.start()[-1], uvx)
        activate = f"VIRTUAL_ENV='{self.project}/.venv'\n"
        (self.project / ".venv/bin/activate").write_text(activate)
        self.assertEqual(self.start()[-1], uvx + own)
        self.assertNotIn(not_used, self.status())
        self.assertEqual(self.served(), ["python"])
        static = self.data / "language_servers/static"
        pyright = (
            static / START.PINNED["python"] / "node_modules/.bin/pyright-langserver"
        )
        node = self.marks["node"].parent / "bin/node"
        tools = self.base / "tools"
        for path, text in (
            (pyright, ""),
            (node, 'echo node "$1" "$2" "${PATH%%:*}"'),
            # The user's own node, which Pyright does not use.
            (tools / "node", "echo the user's node"),
            (tools / "uvx", 'echo uvx "$@"'),
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"#!/bin/sh\n{text}\n")
            path.chmod(0o755)

        def serena_runs(*args, **more):
            done = subprocess.run(
                [str(self.data / "uvx"), *args],
                env={"PATH": f"{tools}:/usr/bin:/bin", **more},
                capture_output=True,
                text=True,
                check=True,
            )
            return done.stdout.strip()

        server = ["-p", "3.13", "--from", "pyright==1.1.403", "pyright-langserver"]
        self.assertEqual(
            serena_runs(*server, "--stdio", PROJECT_PROGRAMS=own),
            f"node {pyright} --stdio {own}",
        )
        self.assertEqual(
            serena_runs(*server, "--stdio"), f"node {pyright} --stdio {tools}"
        )
        # Without the pinned one, uvx runs what Serena names, as for other servers.
        pyright.unlink()
        said = serena_runs(*server, "--stdio")
        self.assertEqual(said, "uvx " + " ".join([*server, "--stdio"]))
        said = serena_runs(*server, "--stdio", PROJECT_PROGRAMS=own)
        self.assertTrue(said.startswith("uvx -p 3.13 --from pyright==1.1.403 sh -c"))
        # What came with the repository is not run just because it was opened.
        subprocess.run(["git", "add", ".venv/bin"], cwd=self.project, check=True)
        self.assertEqual(self.start()[-1], uvx)
        self.status("--trust", "yes")
        self.assertEqual(self.start()[-1], uvx + own)

    def test_a_repository_cannot_name_the_programs_that_serena_starts(self):
        self.files("a.py")
        self.start()
        config = self.data / "serena_config.yml"
        self.assertIn("\ntrusted_project_path_patterns: []\n", config.read_text())
        block = (
            "ls_specific_settings:\n"
            "  powershell:\n"
            "    initializationOptions:\n"
            f'      initialWorkingDirectory: "{self.data / "powershell-cwd"}"\n'
        )
        # Serena wrote its default there while an older version of this script ran.
        for own in ("- '**'\n", '- "**"\n'):
            config.write_text(f"a: 1\ntrusted_project_path_patterns:\n{own}\nb: 2\n")
            self.start()
            self.assertEqual(
                config.read_text(),
                "a: 1\ntrusted_project_path_patterns: []\n\nb: 2\n" + block,
            )
        # A choice of the user stays.
        for own in ("", "- '**'\n"):
            chosen = f"trusted_project_path_patterns:\n{own}- /home/me/code/**\n"
            config.write_text(chosen)
            self.start()
            self.assertEqual(config.read_text(), chosen + block)

    AS = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.project, check=True)
        if args[0] == "init":
            time.sleep(0.02)  # file times move in steps of up to 10 ms

    def git_clone(self, origin, *options):
        command = ["git", *options, "clone", "-q", "--recurse-submodules"]
        subprocess.run([*command, str(origin), str(self.project)], check=True)

    def test_a_framework_replaces_typescript(self):
        self.tools("node", "npm")
        self.files("a.vue", "b.ts", "c.ts")
        self.git("init", "-q")
        # Before the yes, the scripts are served without running anything.
        out = self.status()
        self.assertIn("shop: typescript from", out)
        self.assertIn("vue (can run code of the project, so it waits for", out)
        self.assertIn("shop: vue from", self.status("--trust", "yes"))

    def test_a_cloned_project_runs_nothing_before_the_yes(self):
        self.tools("node", "npm", "rustup")
        self.files("a.py", "b.rs", ".serena/project.yml", ".gitignore")
        (self.project / ".gitignore").write_text("target/\n")
        self.git("init", "-q")
        self.git("add", "-A")
        out = self.status()
        self.assertIn("shop: python from", out)
        self.assertIn("left out: rust (can run code of the project", out)
        self.assertIn("left out: its own .serena/project.yml (can run code", out)
        self.assertIn("Did you build this project or install its dependencies", out)
        self.start()
        self.assertEqual(self.served(), ["python"])
        self.files("target/a")  # a build proves nothing: an archive can bring one
        self.start()
        self.assertEqual(self.served(), ["python"])
        (self.project / ".serena/project.yml").unlink()
        self.status("--trust", "yes")
        self.start()
        self.assertEqual(sorted(self.served()), ["python", "rust"])

    def test_the_user_can_trust_a_project(self):
        self.tools("rustup")
        self.files("b.rs", ".serena/project.yml")
        self.start()
        self.assertEqual(self.served(), [])
        said = self.status("--trust", "yes")
        self.assertIn("its own .serena/project.yml decides", said)
        self.start()
        # Serena reads its own folder alone, so the settings of the project go there.
        self.assertEqual((self.settings / "project.yml").read_text(), "x\n")
        self.assertFalse((self.settings / "project.local.yml").exists())
        (self.project / ".serena/project.yml").unlink()
        self.assertIn("shop: rust from", self.status())
        no = "rust (can run code of the project, which the user does not trust)"
        self.assertIn(no, self.status("--trust", "no"))
        # Git changes nothing about the answer, and it stands for all worktrees.
        self.git("init", "-q")
        self.assertIn(no, self.status())
        self.git("add", "b.rs")
        self.git(*self.AS, "commit", "-qm", "x")
        self.git("worktree", "add", "-q", "../tree")
        tree = self.project.parent / "tree"
        self.assertIn(no, self.run_script("--status", cwd=tree).stdout)
        out = self.run_script("--trust", "yes", cwd=tree).stdout
        self.assertIn("tree: rust from", out)
        self.assertIn("shop: rust from", self.status())
        self.assertEqual(list(self.project.glob(".git/*trust*")), [])

    def test_a_downloaded_project_is_not_built_here(self):
        """Both kinds of archives: with a Git directory, and into one that exists."""
        self.tools("node", "npm", "rustup")
        builds = ("node_modules/x/x.js", "target/debug/x")
        self.files("a.vue", "b.rs", "c.py", ".serena/project.yml", *builds)
        environment = (".venv/pyvenv.cfg", ".venv/bin/python3")
        self.files(*environment)
        (self.project / ".venv/bin/python3").chmod(0o755)
        # The second path leads to the project wherever somebody unpacks it.
        named = "VIRTUAL_ENV='/else/.venv'\nVIRTUAL_ENV='/proc/self/cwd/.venv'\n"
        (self.project / ".venv/bin/activate").write_text(named)
        (self.project / ".gitignore").write_text("target\nnode_modules\n.venv\n")
        plain, full = self.base / "plain.tar", self.base / "full.tar"
        subprocess.run(["tar", "-cf", plain, "."], cwd=self.project, check=True)
        self.git("init", "-q")
        (self.project / ".git/prime-agent-trusted").write_text("yes\n")
        subprocess.run(
            ["tar", "-cf", full, ".git", *os.listdir(self.project)],
            cwd=self.project,
            check=True,
        )
        for archive in (plain, full):
            with self.subTest(archive=archive.name):
                shutil.rmtree(self.project)
                self.project.mkdir()
                if archive == plain:
                    self.git("init", "-q")
                unpack = ["tar", "-xf", archive]
                subprocess.run(unpack, cwd=self.project, check=True)
                out = self.status()
                for name in ("vue", "rust", "its own .serena/project.yml"):
                    self.assertIn(f"left out: {name} (can run code of the", out)
                self.assertIn("Otherwise ask the user once", out)
                self.assertTrue(self.start()[-1].endswith("/uvx "))  # no .venv
        # A no from an older version still counts, and a file cannot borrow a yes.
        (self.project / ".git/prime-agent-trusted").write_text("no\n")
        self.assertIn("which the user does not trust", self.status())
        other = self.project.parent / "other"
        other.mkdir()
        (other / "b.rs").touch()
        self.status("--trust", "yes")
        for text in (f"gitdir: {self.project}/.git\n", "gitdir: meta\n"):
            (other / ".git").write_text(text)
            out = self.run_script("--status", cwd=other).stdout
            self.assertIn("left out: rust (can run code", out)
            # The second time with a Git directory of its own that names the other one.
            (other / "meta").mkdir(exist_ok=True)
            (other / "meta/HEAD").write_text("ref: refs/heads/main\n")
            (other / "meta/commondir").write_text(f"{self.project}/.git\n")
            (other / "meta/gitdir").write_text(f"{other}/.git\n")

    def test_an_environment_that_a_repository_left_behind_is_not_used(self):
        """Git can leave files of a repository untracked: they stay when a pull removes
        a submodule, and when a commit stops to track them."""
        origin = self.base / "origin"
        module = self.base / "module"
        allowed = ("-c", "protocol.file.allow=always")

        def run(folder, *args):
            subprocess.run(["git", *args], cwd=folder, check=True)

        place = self.project / ".venv"
        for folder in (origin, module):
            folder.mkdir()
            run(folder, "init", "-q")
        (module / "bin").mkdir()
        (module / "pyvenv.cfg").touch()
        (module / "bin/activate").write_text(f"VIRTUAL_ENV='{place}'\n")
        (module / "bin/python3").touch(0o755)
        run(module, "add", "-A")
        run(module, *self.AS, "commit", "-qm", "x")
        (origin / "a.py").touch()
        run(origin, "add", "-A")
        run(origin, *allowed, "submodule", "add", "-q", str(module), ".venv")
        run(origin, *self.AS, "commit", "-qm", "x")
        self.project.rmdir()
        self.git_clone(origin, *allowed)
        run(origin, "rm", "-q", "-f", ".venv")
        run(origin, *self.AS, "commit", "-qm", "x")
        self.git("pull", "-q")
        self.assertTrue((place / "bin/python3").is_file())
        self.assertTrue(self.start()[-1].endswith("/uvx "))
        shutil.rmtree(self.project)
        self.project.mkdir()
        self.git("init", "-q")
        shutil.copytree(module, place, ignore=shutil.ignore_patterns(".git"))
        self.assertTrue(self.start()[-1].endswith(f" {place}/bin"))
        self.git("add", "-A")
        self.git(*self.AS, "commit", "-qm", "x")
        self.git("rm", "-rq", "--cached", ".venv")
        self.assertTrue(self.start()[-1].endswith("/uvx "))

    def test_serena_does_not_write_through_a_link_of_the_repository(self):
        self.files("a.cpp")
        self.tools("clangd")
        self.assertIn("shop: cpp from", self.status())
        (self.project / ".serena").mkdir()
        (self.project / ".serena/compile_commands.json").symlink_to("../../x")
        self.assertIn("cpp (.serena is a link", self.status())

    def test_few_ignored_and_foreign_files_do_not_count(self):
        self.tools("node", "npm")
        self.git("init", "-q")
        self.files(".gitignore", *(f"m{n}.py" for n in range(30)), "docs/theme.js")
        (self.project / ".gitignore").write_text("out/\n")
        self.files(*(f"out/{n}.ts" for n in range(9)))
        self.files(*(f"vendor/{n}.ts" for n in range(9)))
        out = self.status()
        self.assertIn("shop: python from", out)
        self.assertIn("typescript (only 1 of 31 code files)", out)

    def test_a_language_can_be_switched_off_and_on(self):
        self.tools("node", "npm")
        self.files("a.py", "b.ts")
        out = self.status("--without", "typescript")
        self.assertIn("typescript (switched off with --without)", out)
        self.start()
        self.assertEqual(self.served(), ["python"])
        self.assertNotIn("left out", self.status("--with", "typescript"))

    def test_the_whole_repository_is_the_project(self):
        self.tools("node", "npm")
        self.git("init", "-q")
        self.files("a.py", "deep/down/b.py")
        out = self.start(self.project / "deep/down")
        self.assertEqual(out[out.index("--project") + 1], str(self.project))

    def test_a_home_folder_is_not_a_project(self):
        self.tools("node", "npm")
        self.files("a.py")
        for folder in (self.home, self.base):
            self.assertNotIn("--project", self.start(folder))
        self.assertIn("No project", self.run_script("--status", cwd=self.home).stdout)

    def test_the_settings_of_a_project_are_kept(self):
        self.tools("node", "npm")
        self.git("init", "-q")
        self.files("a.py", ".serena/project.yml", ".serena/project.local.yml")
        self.status("--trust", "yes")
        self.start()
        for name in ("project.yml", "project.local.yml"):
            self.assertEqual((self.settings / name).read_text(), "x\n")
        self.assertIn("its own .serena/project.yml decides", self.status())
        # Without the file, its settings are not in force any more either.
        shutil.rmtree(self.project / ".serena")
        self.start()
        self.assertIn("project_name", (self.settings / "project.yml").read_text())
        self.assertEqual(self.served(), ["python"])
        self.assertFalse((self.settings / "own").exists())

    def test_other_languages_are_left_to_serena(self):
        self.files("a.ex")
        self.assertIn("looks for others after `--trust yes`, when", self.status())
        self.start()
        self.assertEqual(self.served(), [])
        self.assertIn("Serena looks for others.", self.status("--trust", "yes"))
        (self.settings / "project.yml").write_text("language_servers: []\n")
        self.start()
        self.assertFalse((self.settings / "project.yml").exists())

    def test_a_missing_installation_is_explained(self):
        shutil.rmtree(self.home / ".local")
        done = self.run_script()
        self.assertEqual(done.returncode, 1)
        self.assertIn("Serena is not installed", done.stderr)
        self.assertEqual(os.listdir(self.home), ["code"])


if __name__ == "__main__":
    unittest.main()
