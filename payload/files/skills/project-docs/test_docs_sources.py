#!/usr/bin/env python3
"""Tests for docs_sources.py."""

from __future__ import annotations

import http.server
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from pathlib import Path
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parent
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))

import docs_sources  # noqa: E402
import project_sources  # noqa: E402
import source_items  # noqa: E402

SCRIPT = SKILL_DIR / "docs_sources.py"
GITHUB = "https://github.com/team/docs"
GITLAB = "https://gitlab.example.com/group/sub/docs"


def configured(result):
    """Return result with only the configured fields of each source."""
    added = ("copy", "fetch_command", "label", "path", "problem", "scope")
    sources = [
        {key: value for key, value in source.items() if key not in added}
        for source in result["sources"]
    ]
    return {**result, "sources": sources}


class ConfigParseTests(unittest.TestCase):
    def test_a_description_is_one_short_line(self):
        source = {"type": "url", "location": "https://example.com/"}
        text = "API rules;\n  read them before you change an endpoint."
        (found,), _ = docs_sources.parse_config({**source, "description": text})
        self.assertEqual(
            found["description"], "API rules; read them before you change an endpoint."
        )
        (found,), _ = docs_sources.parse_config({**source, "description": "x" * 900})
        self.assertEqual(len(found["description"]), docs_sources.MAX_DESCRIPTION)
        with self.assertRaisesRegex(ValueError, "'description' must be a string"):
            docs_sources.parse_config({**source, "description": ["x"]})

    def test_legacy_git_full(self):
        data = {
            "type": "git",
            "location": "https://example.com/docs.git",
            "ref": "main",
            "paths": ["docs", "api"],
            "name": "Docs",
            "auth_env": "DOCS_TOKEN",
        }
        sources, is_unset = docs_sources.parse_config(data)
        self.assertFalse(is_unset)
        self.assertEqual(sources, [data])
        self.assertEqual(
            set(sources[0]),
            {"type", "location", "ref", "paths", "name", "auth_env"},
        )

    def test_legacy_minimal_omits_optional_fields(self):
        sources, is_unset = docs_sources.parse_config(
            {"type": "url", "location": "https://example.com/docs"}
        )
        self.assertFalse(is_unset)
        self.assertEqual(
            sources,
            [{"type": "url", "location": "https://example.com/docs"}],
        )
        self.assertEqual(set(sources[0]), {"type", "location"})

    def test_legacy_path(self):
        sources, is_unset = docs_sources.parse_config(
            {"type": "path", "location": "/srv/docs"}
        )
        self.assertFalse(is_unset)
        self.assertEqual(sources, [{"type": "path", "location": "/srv/docs"}])

    def test_legacy_unset(self):
        sources, is_unset = docs_sources.parse_config({"type": "unset", "location": ""})
        self.assertTrue(is_unset)
        self.assertEqual(sources, [])

    def test_multi_sources_normalized_and_duplicates(self):
        data = {
            "sources": [
                {
                    "type": "git",
                    "location": "https://example.com/a.git",
                    "ref": "main",
                    "paths": ["docs"],
                    "name": "A",
                    "auth_env": "A_TOKEN",
                },
                {"type": "url", "location": "https://example.com/b"},
                {"type": "url", "location": "https://example.com/b"},
                {"type": "path", "location": "/srv/docs"},
            ]
        }
        sources, is_unset = docs_sources.parse_config(data)
        self.assertFalse(is_unset)
        self.assertEqual(sources, data["sources"])
        self.assertEqual(len(sources), 4)
        self.assertEqual(set(sources[1]), {"type", "location"})

    def test_valid_optional_fields(self):
        cases = [
            {"type": "git", "location": "https://x", "ref": "v1.2.3"},
            {"type": "git", "location": "https://x", "paths": ["a", "b/c"]},
            {"type": "url", "location": "https://x", "name": "Docs"},
            {"type": "url", "location": "https://x", "auth_env": "DOCS_TOKEN"},
            {"type": "url", "location": "https://x", "auth_env": "_a1"},
        ]
        for data in cases:
            with self.subTest(data=data):
                sources, is_unset = docs_sources.parse_config(data)
                self.assertFalse(is_unset)
                self.assertEqual(sources, [data])

    def test_invalid_configs_raise(self):
        cases = {
            "not-object-list": [],
            "not-object-str": "x",
            "not-object-null": None,
            "secret-legacy-key": {
                "type": "url",
                "location": "https://x",
                "access_token": "x",
            },
            "missing-type": {"location": "https://x"},
            "bad-type": {"type": "ftp", "location": "https://x"},
            "non-string-type": {"type": 1, "location": "https://x"},
            "missing-location": {"type": "url"},
            "non-string-location": {"type": "url", "location": 5},
            "empty-location-url": {"type": "url", "location": ""},
            "whitespace-location-path": {"type": "path", "location": "   "},
            "unset-with-location": {"type": "unset", "location": "/tmp/docs"},
            "ref-empty": {"type": "git", "location": "https://x", "ref": ""},
            "ref-whitespace": {"type": "git", "location": "https://x", "ref": "  "},
            "ref-non-string": {"type": "git", "location": "https://x", "ref": 1},
            "ref-on-url": {
                "type": "url",
                "location": "https://x",
                "ref": "main",
            },
            "ref-on-path": {
                "type": "path",
                "location": "/x",
                "ref": "main",
            },
            "ref-on-unset": {
                "type": "unset",
                "location": "",
                "ref": "main",
            },
            "paths-not-list": {
                "type": "git",
                "location": "https://x",
                "paths": "docs",
            },
            "paths-empty": {
                "type": "git",
                "location": "https://x",
                "paths": [],
            },
            "paths-empty-item": {
                "type": "git",
                "location": "https://x",
                "paths": ["docs", ""],
            },
            "paths-whitespace-item": {
                "type": "git",
                "location": "https://x",
                "paths": ["  "],
            },
            "paths-non-string": {
                "type": "git",
                "location": "https://x",
                "paths": [1],
            },
            "paths-parent": {"type": "path", "location": ".", "paths": ["a/../../x"]},
            "paths-parent-url": {
                "type": "url",
                "location": "https://x",
                "paths": [".."],
            },
            "name-non-string": {
                "type": "url",
                "location": "https://x",
                "name": 5,
            },
            "auth-env-empty": {
                "type": "url",
                "location": "https://x",
                "auth_env": "",
            },
            "auth-env-leading-digit": {
                "type": "url",
                "location": "https://x",
                "auth_env": "1TOKEN",
            },
            "auth-env-dash": {
                "type": "url",
                "location": "https://x",
                "auth_env": "BAD-NAME",
            },
            "auth-env-space": {
                "type": "url",
                "location": "https://x",
                "auth_env": "BAD NAME",
            },
            "auth-env-non-string": {
                "type": "url",
                "location": "https://x",
                "auth_env": 5,
            },
            "sources-not-array": {"sources": {}},
            "sources-item-not-object": {"sources": ["x"]},
            "sources-item-secret-key": {
                "sources": [{"type": "url", "location": "https://x", "api_key": 1}]
            },
            "sources-item-unset": {"sources": [{"type": "unset", "location": ""}]},
            "sources-item-missing-type": {"sources": [{"location": "https://x"}]},
            "sources-item-bad-type": {
                "sources": [{"type": "ftp", "location": "https://x"}]
            },
            "sources-item-missing-location": {"sources": [{"type": "url"}]},
            "sources-item-empty-location": {
                "sources": [{"type": "url", "location": ""}]
            },
            "sources-item-ref-on-url": {
                "sources": [{"type": "url", "location": "https://x", "ref": "main"}]
            },
            "sources-item-paths-empty": {
                "sources": [{"type": "url", "location": "https://x", "paths": []}]
            },
            "sources-mixed-with-legacy": {
                "sources": [{"type": "url", "location": "https://x"}],
                "type": "url",
                "location": "https://y",
            },
            "sources-mixed-with-extra": {
                "sources": [{"type": "url", "location": "https://x"}],
                "extra": True,
            },
        }
        for label, data in cases.items():
            with self.subTest(label=label):
                with self.assertRaises(ValueError):
                    docs_sources.parse_config(data)


class ResolverTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.repo = root / "repo"
        self.home = root / "home"
        self.repo.mkdir()
        self.home.mkdir()

    def _write(self, scope, data):
        base = self.repo if scope == "repo" else self.home
        path = base / ".prime" / "agent" / "docs-source.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def _repo_result(self, folder=None):
        return docs_sources.resolve_sources(folder or self.repo, self.home)

    def test_config_is_found_from_a_subfolder_up_to_the_git_root_only(self):
        deep = self.repo / "src" / "deep"
        deep.mkdir(parents=True)
        self._write("repo", {"type": "path", "location": "docs"})
        # Without a Git root, nothing shows where the project starts.
        self.assertEqual(self._repo_result(deep)["scope"], "none")
        (self.repo / ".git").mkdir()
        (self.repo / "docs").mkdir()
        result = self._repo_result(deep)
        self.assertEqual(result["scope"], "repo")
        self.assertEqual(result["sources"][0]["path"], str(self.repo / "docs"))
        self.assertNotIn("problem", result["sources"][0])

        nearer = self.repo / "src" / docs_sources.CONFIG
        nearer.parent.mkdir(parents=True)
        nearer.write_text('{"type": "url", "location": "https://near"}')
        self.assertEqual(self._repo_result(deep)["config_path"], str(nearer))
        nearer.write_text('{"type": "unset", "location": ""}')
        self.assertEqual(
            self._repo_result(deep)["config_path"], str(self.repo / docs_sources.CONFIG)
        )
        nearer.write_text("{}")
        self.assertFalse(self._repo_result(deep)["ok"])

    def test_config_above_the_git_root_is_not_used(self):
        inner = self.repo / "vendor" / "other"
        (inner / ".git").mkdir(parents=True)
        self._write("repo", {"type": "url", "location": "https://outer"})
        self.assertEqual(self._repo_result(inner)["scope"], "none")

    def test_linked_worktree_uses_the_uncommitted_config_of_the_main_checkout(self):
        env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            "HOME": str(self.home),
        }
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
        linked = self.repo.parent / "linked"
        for args in (
            ("init", "-q"),
            ("commit", "-q", "--allow-empty", "--no-gpg-sign", "-m", "x"),
            ("worktree", "add", "-q", str(linked)),
        ):
            subprocess.run(
                ["git", *identity, *args],
                cwd=self.repo,
                env=env,
                capture_output=True,
                check=True,
            )
        self._write("repo", {"type": "path", "location": "docs"})
        (self.repo / "docs").mkdir()
        result = self._repo_result(linked)
        self.assertEqual(result["config_path"], str(self.repo / docs_sources.CONFIG))
        self.assertEqual(result["sources"][0]["path"], str(self.repo / "docs"))

    def test_home_repository_config_is_the_global_one(self):
        (self.home / ".git").mkdir()
        self._write("global", {"type": "url", "location": "https://global"})
        self.assertEqual(self._repo_result(self.home)["scope"], "global")

    def test_sources_get_labels_absolute_paths_and_known_problems(self):
        (self.repo / "guide").mkdir()
        (self.repo / "docs").mkdir()
        self._write(
            "repo",
            {
                "sources": [
                    {"type": "path", "location": "guide", "name": " Style  guide "},
                    {"type": "path", "location": "docs", "paths": ["a.md"]},
                    {"type": "path", "location": "gone"},
                    {
                        "type": "url",
                        "location": "https://docs.internal.example",
                        "auth_env": "DOCS_TEST_TOKEN",
                    },
                ]
            },
        )
        with mock.patch.dict(os.environ):
            os.environ.pop("DOCS_TEST_TOKEN", None)
            sources = self._repo_result()["sources"]
            os.environ["DOCS_TEST_TOKEN"] = "x"
            self.assertNotIn("problem", self._repo_result()["sources"][3])
        self.assertEqual(
            [source["label"] for source in sources],
            ["Style guide", "path source 2", "path source 3", "url source 4"],
        )
        self.assertEqual(
            [source.get("path") for source in sources],
            [
                str(self.repo / "guide"),
                str(self.repo / "docs"),
                str(self.repo / "gone"),
                None,
            ],
        )
        self.assertEqual(
            [source.get("problem") for source in sources],
            [
                None,
                "not found in it: a.md",
                "folder or file not found",
                "environment variable DOCS_TEST_TOKEN is not set",
            ],
        )

    def test_a_projects_file_names_no_local_folder_outside_the_project(self):
        (self.home / "private").mkdir()
        (self.repo / "docs").mkdir()
        (self.repo / "link").symlink_to(self.home / "private")
        outside = [
            {"type": "path", "location": "~"},
            {"type": "path", "location": str(self.home / "private")},
            {"type": "path", "location": "../home"},
            {"type": "path", "location": "link"},
            {"type": "git", "location": "~/private"},
        ]
        inside = [
            {"type": "path", "location": "docs"},
            {"type": "path", "location": str(self.repo / "docs/../docs")},
        ]
        config = self._write("repo", {"sources": outside + inside})
        sources = self._repo_result()["sources"]
        self.assertEqual(
            [source.get("problem") for source in sources],
            [docs_sources.OUTSIDE] * len(outside) + [None] * len(inside),
        )
        self.assertNotIn("hint", sources[0])  # its files are not even listed
        # The user's own file may name them, also beside the project's file.
        self._write("global", {"sources": outside[1:2]})
        sources = self._repo_result()["sources"]
        self.assertEqual(sources[-1]["path"], str(self.home / "private"))
        self.assertEqual(sources[-1]["scope"], "global")
        self.assertNotIn("problem", sources[-1])
        self.assertEqual(len(sources), len(outside) + len(inside))
        config.unlink()
        self._write("global", {"sources": outside})
        for source in self._repo_result()["sources"]:
            self.assertNotEqual(source.get("problem"), docs_sources.OUTSIDE)
        # The project is the folder of its file, also below the Git root.
        (self.repo / ".git").mkdir()
        self._write("global", {"sources": []})
        nested = self.repo / "docs" / docs_sources.CONFIG
        nested.parent.mkdir(parents=True)
        nested.write_text(json.dumps({"sources": [{"type": "path", "location": ".."}]}))
        (source,) = self._repo_result(self.repo / "docs")["sources"]
        self.assertEqual(source["problem"], docs_sources.OUTSIDE)

    def test_a_projects_file_names_no_file_address(self):
        # Git reads these otherwise than Python: it does not cut at ? and #, keeps
        # tabs, and makes emb7/..git of emb7/. So none of them is checked, all wait.
        addresses = [
            f"file://{self.repo}/checkout",
            f"file://{self.home}/private",
            f"file://{self.repo}/h#x",
            f"file://{self.repo}/q?x",
            f"file://{self.repo}/t\tx",
            f"file://{self.repo}/emb7/.",
            f"FILE://{self.repo}/checkout",
            f"file:{self.repo}/checkout",
        ]
        sources = [{"type": "git", "location": address} for address in addresses]
        config = self._write("repo", {"sources": sources})
        found = self._repo_result()["sources"]
        self.assertEqual(
            [source.get("problem") for source in found],
            [docs_sources.FILE_ADDRESS] * len(addresses),
        )
        for source in found:
            docs_sources.add_fetch_command(source, self.repo, self.home)
            self.assertNotIn("fetch_command", source)
        # In the user's own file they are the user's.
        config.unlink()
        self._write("global", {"sources": sources[:2]})
        for source in self._repo_result()["sources"]:
            self.assertNotIn("problem", source)
            docs_sources.add_fetch_command(source, self.repo, self.home)
            self.assertIn("fetch_command", source)

    def test_a_projects_file_names_no_site_of_this_computer(self):
        nearby = [
            {"type": "url", "location": location}
            for location in (
                "http://localhost:8000/docs/",
                "http://127.0.0.1/",
                "http://127.1/",
                "http://2130706433/",
                "http://[::1]/",
                "http://[::ffff:127.0.0.1]/",
                "http://0.0.0.0/",
                "http://api.localhost/",
                "http://169.254.169.254/latest/meta-data/",
                "http://metadata.google.internal/",
                "http://100.100.100.200/latest/meta-data/",
                "http://[fd00:ec2::254]/",
                "http://[fd00:ec2::254%251]/",
                "http://localhost.localdomain/",
                "http://[fd00:ec2::23]/v1/credentials",
                "http://168.63.129.16/",
                "http://instance-data.ec2.internal/latest",
                "http://api.localhost.localdomain./",
                "http://ip6-localhost/",
                "http://ip6-loopback/",
                "http://_outbound/",
                "http://ⓛocalhost/",
            )
        ]
        nearby += [
            {"type": "git", "location": "http://localhost/docs.git"},
            {"type": "git", "location": "git@127.0.0.1:team/docs.git"},
            # Git reads both as localhost, and the codec of Python does not.
            {"type": "git", "location": "http://🄻ocalhost/docs.git"},
            {"type": "git", "location": "http://local\u2064host/docs.git"},
        ]
        fine = [
            {"type": "url", "location": "https://docs.example.com/"},
            {"type": "url", "location": "https://beef.cafe/"},
            {"type": "url", "location": "https://bücher.example/"},
            {"type": "url", "location": "http://10.1.2.3/docs/"},  # an intranet
            {"type": "git", "location": "git@example.com:team/docs.git"},
        ]
        config = self._write("repo", {"sources": nearby + fine})
        sources = self._repo_result()["sources"]
        self.assertEqual(
            [source.get("problem") for source in sources],
            [docs_sources.NEARBY] * len(nearby) + [None] * len(fine),
        )
        docs_sources.add_fetch_command(sources[0], self.repo, self.home)
        self.assertNotIn("fetch_command", sources[0])
        config.unlink()
        self._write("global", {"sources": nearby})
        for source in self._repo_result()["sources"]:
            self.assertNotIn("problem", source)

    def test_a_bare_repository_in_the_project_needs_a_yes(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        for args in (("--bare", "docs.git"), ("checkout",), ("../home/private",)):
            subprocess.run(
                ["git", "init", "-q", *args], cwd=self.repo, env=env, check=True
            )
        (self.repo / "link.git").symlink_to(self.home / "private/.git")
        (self.repo / "gitfile").write_text(f"gitdir: {self.home}/private/.git\n")
        (self.repo / "dangling.git/objects").mkdir(parents=True)
        (self.repo / "dangling.git/refs").mkdir()
        (self.repo / "dangling.git/HEAD").symlink_to("refs/heads/nothing")
        sources = [
            {"type": "git", "location": "docs.git"},
            # Git opens docs.git, link.git and the repository that the file names.
            {"type": "git", "location": "./docs"},
            {"type": "git", "location": "link.git"},
            {"type": "git", "location": "./link"},
            {"type": "git", "location": "./gitfile"},
            {"type": "git", "location": "./dangling"},
            {"type": "git", "location": "dangling.git"},
            {"type": "git", "location": "checkout"},
            {"type": "git", "location": "./checkout/"},
            {"type": "path", "location": "docs.git"},
        ]
        config = self._write("repo", {"sources": sources})
        found = self._repo_result()["sources"]
        problems = [source.get("problem") for source in found]
        bare, outside = docs_sources.BARE, docs_sources.OUTSIDE
        expected = [bare, bare, outside, outside, bare, bare, bare, None, None, None]
        self.assertEqual(problems, expected)
        config.unlink()
        self._write("global", {"sources": sources})
        for source in self._repo_result()["sources"]:
            self.assertNotIn(source.get("problem"), docs_sources.ASK_FIRST)

    def test_credentials_in_a_location_are_refused_without_repeating_them(self):
        for location, refused in (
            ("https://user:hunter2@example.com/docs.git", True),
            (f"https://hunter2{'x' * 20}@example.com/docs.git", True),
            ("https://glpat-hunter2@example.com/docs.git", True),
            ("https://team@dev.azure.com/team/project/_git/docs", False),
            # As Azure DevOps gives it, also for a team with a long name.
            (f"https://{'team-' * 6}x@dev.azure.com/{'team-' * 6}x/a/_git/b", False),
            (f"https://{'hunter2-' * 4}x@dev.azure.com/{'hunter2-' * 4}/a", True),
            (f"https://ghp_hunter2{'x' * 9}@a.com/ghp_hunter2{'x' * 9}/a", True),
            ("ssh://git:hunter2@example.com/docs.git", True),
            ("ssh://git@example.com/docs.git", False),
            ("git@example.com:team/docs.git", False),
        ):
            with self.subTest(location=location):
                self._write("repo", {"type": "git", "location": location})
                result = self._repo_result()
                self.assertEqual(result["ok"], not refused)
                self.assertNotIn("hunter2", json.dumps(result))

    def test_missing_files_returns_none(self):
        result = configured(docs_sources.resolve_sources(self.repo, self.home))
        self.assertEqual(
            result,
            {
                "ok": True,
                "scope": "none",
                "config_path": None,
                "sources": [],
                "errors": [],
            },
        )
        self.assertEqual(
            docs_sources.resolve_sources(str(self.repo), str(self.home)),
            result,
        )

    def test_global_legacy_config(self):
        source = {"type": "url", "location": "https://docs.example.com"}
        path = self._write("global", source)
        result = configured(docs_sources.resolve_sources(self.repo, self.home))
        self.assertEqual(
            result,
            {
                "ok": True,
                "scope": "global",
                "config_path": str(path),
                "sources": [source],
                "errors": [],
            },
        )

    def test_global_sources_stay_active_next_to_those_of_the_project(self):
        shared = {"type": "url", "location": "https://global"}
        repo_sources = [
            {"type": "url", "location": "https://one"},
            {"type": "path", "location": "docs"},
        ]
        # A source that is in both files appears once.
        self._write("global", {"sources": [repo_sources[1], shared]})
        repo_path = self._write("repo", {"sources": repo_sources})
        found = docs_sources.resolve_sources(self.repo, self.home)
        # Other folders of the same place are another source.
        focus = {**repo_sources[1], "paths": ["api"]}
        self._write("global", focus)
        other = docs_sources.resolve_sources(self.repo, self.home)["sources"]
        self.assertEqual(other[2].get("paths"), ["api"])
        self.assertEqual(
            [(x["label"], x.get("scope")) for x in found["sources"]],
            [
                ("url source 1", None),
                ("path source 2", None),
                ("url source 4", "global"),
            ],
        )
        result = configured(found)
        self.assertEqual(
            result,
            {
                "ok": True,
                "scope": "repo",
                "config_path": str(repo_path),
                "sources": [*repo_sources, shared],
                "errors": [],
            },
        )

    def test_one_name_in_both_files_gets_two_labels(self):
        address = "https://git.example.com/{}/kit"
        kit = {"type": "git", "name": "kit"}
        other = {**kit, "location": address.format("b"), "use": "reference"}
        book = {**kit, "location": address.format("c"), "name": "book"}
        self._write("repo", {**kit, "location": address.format("a")})
        self._write("global", {"sources": [other, book]})
        labels = [source["label"] for source in self._repo_result()["sources"]]
        self.assertEqual(labels, ["kit", "kit (own file)", "book"])

    def test_a_project_without_its_last_source_uses_the_global_ones(self):
        self._write("repo", {"sources": []})
        result = docs_sources.resolve_sources(self.repo, self.home)
        self.assertEqual((result["ok"], result["scope"]), (True, "none"))
        shared = {"type": "url", "location": "https://global"}
        self._write("global", shared)
        result = configured(docs_sources.resolve_sources(self.repo, self.home))
        self.assertEqual((result["scope"], result["sources"]), ("global", [shared]))

    def test_an_invalid_global_file_is_named_next_to_the_projects_sources(self):
        self._write("global", "{not valid json")
        repo_source = {"type": "url", "location": "https://repo"}
        repo_path = self._write("repo", repo_source)
        result = configured(docs_sources.resolve_sources(self.repo, self.home))
        self.assertFalse(result["ok"])
        self.assertEqual(result["scope"], "repo")
        self.assertEqual(result["config_path"], str(repo_path))
        self.assertEqual(result["sources"], [repo_source])
        self.assertIn(str(self.home), result["errors"][0])

    def test_repo_unset_falls_back_to_global(self):
        self._write("repo", {"type": "unset", "location": ""})
        global_source = {"type": "git", "location": "https://global.git"}
        global_path = self._write("global", global_source)
        result = configured(docs_sources.resolve_sources(self.repo, self.home))
        self.assertEqual(
            result,
            {
                "ok": True,
                "scope": "global",
                "config_path": str(global_path),
                "sources": [global_source],
                "errors": [],
            },
        )

    def test_repo_unset_and_global_unset_returns_none(self):
        self._write("repo", {"type": "unset", "location": ""})
        self._write("global", {"type": "unset", "location": ""})
        result = configured(docs_sources.resolve_sources(self.repo, self.home))
        self.assertEqual(
            result,
            {
                "ok": True,
                "scope": "none",
                "config_path": None,
                "sources": [],
                "errors": [],
            },
        )

    def test_a_key_of_a_newer_setup_does_not_hide_the_source(self):
        self._write(
            "repo",
            {"sources": [{"type": "url", "location": "https://x", "since": "v9"}]},
        )
        result = docs_sources.resolve_sources(self.repo, self.home)
        self.assertTrue(result["ok"])
        (source,) = result["sources"]
        self.assertEqual(source["location"], "https://x")
        self.assertIn("does not know and ignores: since", source["hint"])
        self.assertNotIn("ignored", source)
        source = {"type": "url", "location": "https://x", "authorization": "x"}
        self._write("repo", {"sources": [source]})
        result = docs_sources.resolve_sources(self.repo, self.home)
        self.assertIn("unknown key(s): authorization", "".join(result["errors"]))

    def test_repo_unset_and_global_missing_returns_none(self):
        self._write("repo", {"type": "unset", "location": ""})
        result = configured(docs_sources.resolve_sources(self.repo, self.home))
        self.assertEqual(result["ok"], True)
        self.assertEqual(result["scope"], "none")
        self.assertEqual(result["config_path"], None)
        self.assertEqual(result["sources"], [])

    def test_invalid_repo_schema_fails_closed_without_global_fallback(self):
        self._write("global", {"type": "url", "location": "https://global"})
        repo_path = self._write(
            "repo", {"type": "url", "location": "https://repo", "name": 1}
        )
        result = configured(docs_sources.resolve_sources(self.repo, self.home))
        self.assertFalse(result["ok"])
        self.assertEqual(result["scope"], "repo")
        self.assertEqual(result["config_path"], str(repo_path))
        self.assertEqual(result["sources"], [])
        self.assertTrue(result["errors"])

    def test_invalid_repo_json_fails_closed_without_global_fallback(self):
        self._write("global", {"type": "url", "location": "https://global"})
        repo_path = self._write("repo", "{not json")
        result = configured(docs_sources.resolve_sources(self.repo, self.home))
        self.assertFalse(result["ok"])
        self.assertEqual(result["scope"], "repo")
        self.assertEqual(result["config_path"], str(repo_path))
        self.assertEqual(result["sources"], [])
        self.assertTrue(result["errors"])

    def test_invalid_global_json_returns_error(self):
        global_path = self._write("global", "{not json")
        result = configured(docs_sources.resolve_sources(self.repo, self.home))
        self.assertFalse(result["ok"])
        self.assertEqual(result["scope"], "global")
        self.assertEqual(result["config_path"], str(global_path))
        self.assertEqual(result["sources"], [])
        self.assertTrue(result["errors"])

    def test_invalid_global_schema_returns_error(self):
        global_path = self._write("global", {"sources": "x"})
        result = configured(docs_sources.resolve_sources(self.repo, self.home))
        self.assertFalse(result["ok"])
        self.assertEqual(result["scope"], "global")
        self.assertEqual(result["config_path"], str(global_path))
        self.assertEqual(result["sources"], [])
        self.assertTrue(result["errors"])

    def test_repo_unset_then_invalid_global_fails(self):
        self._write("repo", {"type": "unset", "location": ""})
        global_path = self._write(
            "global", {"type": "url", "location": "https://x", "name": 1}
        )
        result = configured(docs_sources.resolve_sources(self.repo, self.home))
        self.assertFalse(result["ok"])
        self.assertEqual(result["scope"], "global")
        self.assertEqual(result["config_path"], str(global_path))
        self.assertTrue(result["errors"])

    def test_a_config_that_is_nested_too_deep_is_an_error(self):
        path = Path(self.enterContext(tempfile.TemporaryDirectory()), "docs.json")
        for text in ("[" * 100_000, f"[{'9' * 5000}]"):
            path.write_text(text)
            state, _, error = docs_sources._load_config(path)
            self.assertEqual(state, "error")
            self.assertIn("invalid JSON in", error)

    def test_config_path_is_directory_is_error(self):
        config_dir = self.repo / ".prime" / "agent" / "docs-source.json"
        config_dir.mkdir(parents=True)
        result = configured(docs_sources.resolve_sources(self.repo, self.home))
        self.assertFalse(result["ok"])
        self.assertEqual(result["scope"], "repo")
        self.assertEqual(result["config_path"], str(config_dir))
        self.assertTrue(result["errors"])

    def test_default_home_uses_environment_home(self):
        source = {"type": "url", "location": "https://home"}
        path = self._write("global", source)
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            result = docs_sources.resolve_sources(self.repo)
        self.assertTrue(result["ok"])
        self.assertEqual(result["scope"], "global")
        self.assertEqual(result["config_path"], str(path))
        self.assertEqual(configured(result)["sources"], [source])


class UseTests(unittest.TestCase):
    """What a source is for, which exceptions it has, and where it counts."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.home, self.repo, self.other = base / "home", base / "a", base / "b"
        for folder in (self.home, self.repo, self.other):
            folder.mkdir()
        for repo in (self.repo, self.other):
            (repo / ".git").mkdir()

    def write(self, folder, *sources):
        config = folder / docs_sources.CONFIG
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"sources": sources}), encoding="utf-8")

    def resolve(self, repo):
        return docs_sources.resolve_sources(repo, self.home)

    def test_a_source_has_a_use_and_without_one_it_is_rules(self):
        page = {"type": "url", "location": "https://example.com/"}
        self.assertEqual(docs_sources.use_of(page), "rules")
        for use in docs_sources.USES:
            (found,), _ = docs_sources.parse_config({**page, "use": use})
            self.assertEqual(docs_sources.use_of(found), use)

    def test_an_unknown_use_is_rules_and_does_not_hide_the_other_sources(self):
        page = {"type": "url", "location": "https://example.com/"}
        self.write(self.repo, {**page, "use": "poetry"}, {**page, "use": ["x"]}, page)
        found = self.resolve(self.repo)
        self.assertTrue(found["ok"])
        self.assertEqual(
            [docs_sources.use_of(source) for source in found["sources"]], ["rules"] * 3
        )
        self.assertIn("does not know the use 'poetry'", found["sources"][0]["hint"])
        self.assertNotIn("unknown_use", found["sources"][0])

    def test_exceptions_are_short_lines(self):
        page = {"type": "url", "location": "https://example.com/"}
        (found,), _ = docs_sources.parse_config(
            {**page, "exceptions": ["indent:\n tabs (AGENTS.md)", "x" * 900]}
        )
        self.assertEqual(found["exceptions"][0], "indent: tabs (AGENTS.md)")
        self.assertEqual(len(found["exceptions"][1]), docs_sources.MAX_EXCEPTION)
        for wrong in ("tabs", [""], [1]):
            with self.assertRaisesRegex(ValueError, "'exceptions' must be an array"):
                docs_sources.parse_config({**page, "exceptions": wrong})

    def test_an_entry_with_projects_counts_only_there(self):
        notes = self.home / "notes"
        notes.mkdir()
        entry = {"type": "path", "location": "~/notes", "projects": [str(self.repo)]}
        self.write(self.home, entry)
        found = self.resolve(self.repo)
        self.assertEqual([s["path"] for s in found["sources"]], [str(notes)])
        self.assertNotIn("projects", found["sources"][0])  # it names other projects
        self.assertEqual(self.resolve(self.other)["scope"], "none")

    def test_it_allows_nothing_to_another_repository(self):
        """A repository that names a folder which the user allowed for another one."""
        private = self.home / "private"
        private.mkdir()
        entry = {"type": "path", "location": str(private)}
        self.write(self.home, {**entry, "projects": [str(self.repo)]})
        for repo in (self.repo, self.other):
            self.write(repo, entry)
        allowed = self.resolve(self.repo)["sources"]
        self.assertEqual([s.get("problem") for s in allowed], [None])
        refused = self.resolve(self.other)["sources"]
        self.assertEqual([s["problem"] for s in refused], [docs_sources.OUTSIDE])

    def test_the_entry_for_this_project_goes_before_the_one_for_all(self):
        entry = {"type": "url", "location": "https://example.com/"}
        here = {**entry, "use": "reference", "projects": [str(self.repo)]}
        self.write(self.home, {**entry, "use": "rules"}, here)
        uses = [
            [docs_sources.use_of(source) for source in self.resolve(repo)["sources"]]
            for repo in (self.repo, self.other)
        ]
        self.assertEqual(uses, [["reference"], ["rules"]])

    def test_a_worktree_belongs_to_its_project(self):
        shutil.rmtree(self.repo / ".git")
        git = ["git", "-C", str(self.repo), "-c", "user.name=T", "-c", "user.email=t@t"]
        for command in (
            ["init", "-q"],
            ["commit", "-q", "--allow-empty", "--no-gpg-sign", "-m", "x"],
            ["worktree", "add", "-q", str(self.repo.parent / "tree")],
        ):
            subprocess.run([*git, *command], check=True, capture_output=True)
        entry = {"type": "url", "location": "https://example.com/"}
        self.write(self.home, {**entry, "projects": [str(self.repo)]})
        self.assertEqual(len(self.resolve(self.repo.parent / "tree")["sources"]), 1)

    def test_a_projects_file_cannot_limit_or_widen_it(self):
        page = {"type": "url", "location": "https://example.com/"}
        self.write(self.repo, {**page, "projects": ["/somewhere/else"]})
        (found,) = self.resolve(self.repo)["sources"]
        self.assertIn("ignores: projects", found["hint"])


class CliTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.repo = root / "repo"
        self.home = root / "home"
        self.repo.mkdir()
        self.home.mkdir()

    def _write(self, scope, data):
        base = self.repo if scope == "repo" else self.home
        path = base / ".prime" / "agent" / "docs-source.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def _run(self, *args, cwd=None, env=None):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True,
            text=True,
            cwd=cwd,
            env=env,
            check=False,
        )

    def test_cli_ok_with_json_flag(self):
        sources = [
            {"type": "url", "location": "https://one"},
            {"type": "path", "location": "/srv/docs"},
        ]
        self._write("repo", {"sources": sources})
        proc = self._run("--repo", str(self.repo), "--home", str(self.home), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        expected = docs_sources.resolve_sources(self.repo, self.home)
        for source in expected["sources"]:
            docs_sources.add_fetch_command(source, self.repo, self.home)
        self.assertEqual(payload, expected)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["scope"], "repo")
        self.assertEqual(configured(payload)["sources"], sources)

    def test_cli_ok_without_json_flag_still_prints_json(self):
        source = {"type": "url", "location": "https://global"}
        self._write("global", source)
        proc = self._run("--repo", str(self.repo), "--home", str(self.home))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["scope"], "global")
        self.assertEqual(configured(payload)["sources"], [source])

    def test_cli_invalid_exit_1(self):
        self._write("repo", {"type": "url", "location": "https://x", "name": 1})
        proc = self._run("--repo", str(self.repo), "--home", str(self.home), "--json")
        self.assertEqual(proc.returncode, 1)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["scope"], "repo")
        self.assertTrue(payload["errors"])
        expected = docs_sources.resolve_sources(self.repo, self.home)
        for source in expected["sources"]:
            docs_sources.add_fetch_command(source, self.repo, self.home)
        self.assertEqual(payload, expected)

    def test_cli_no_sources_exit_0(self):
        proc = self._run("--repo", str(self.repo), "--home", str(self.home), "--json")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(
            payload,
            {
                "ok": True,
                "scope": "none",
                "config_path": None,
                "sources": [],
                "errors": [],
            },
        )

    def test_cli_defaults_repo_cwd_and_home_env(self):
        source = {"type": "path", "location": "/srv/docs"}
        self._write("repo", source)
        env = os.environ.copy()
        env["HOME"] = str(self.home)
        proc = self._run("--json", cwd=str(self.repo), env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["scope"], "repo")
        self.assertEqual(configured(payload)["sources"], [source])

    def test_main_function_prints_json_and_returns_code(self):
        self._write("repo", {"type": "url", "location": "https://repo"})
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = docs_sources.main(
                ["--repo", str(self.repo), "--home", str(self.home), "--json"]
            )
        self.assertEqual(code, 0)
        payload = json.loads(buffer.getvalue())
        expected = docs_sources.resolve_sources(self.repo, self.home)
        docs_sources.add_fetch_command(expected["sources"][0], self.repo, self.home)
        self.assertEqual(payload, expected)


class SourceCase(unittest.TestCase):
    """A repository and a home folder, without the settings of the caller."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="with space ")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.repo = self.tmp / "repo"
        self.home = self.tmp / "home"
        self.repo.mkdir()
        self.home.mkdir()
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = self.repo  # the folder that holds the configuration

    def resolve(self, *sources):
        config = self.config / docs_sources.CONFIG
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"sources": list(sources)}), encoding="utf-8")
        return docs_sources.resolve_sources(self.repo, self.home)

    def source(self, kind, location, **fields):
        result = self.resolve({"type": kind, "location": location, **fields})
        self.assertEqual(result["errors"], [])
        return result["sources"][0]

    def check(self, kind, location, **fields):
        source = self.source(kind, location, **fields)
        docs_sources.check_source(source)
        return source

    def stub(self, name, script):
        """Put a program in front of the real one on PATH."""
        folder = self.tmp / "bin"
        folder.mkdir(exist_ok=True)
        path = folder / name
        path.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
        path.chmod(0o755)
        if not os.environ["PATH"].startswith(f"{folder}:"):
            os.environ["PATH"] = f"{folder}:{os.environ['PATH']}"
        return path


class LinkTests(SourceCase):
    def test_copied_links_become_repository_ref_and_paths(self):
        blob = f"{GITHUB}/blob/main/guide/api.md"
        for kind, location, fields, expected in (
            ("git", f"{GITHUB}/tree/main", {}, (GITHUB, "main", None)),
            ("url", f"{GITHUB}/tree/main/guide/", {}, (GITHUB, "main", ["guide"])),
            ("url", f"{blob}?plain=1#L3", {}, (GITHUB, "main", ["guide/api.md"])),
            ("url", f"{GITHUB}/tree/v1/a%20b", {}, (GITHUB, "v1", ["a b"])),
            ("url", f"{GITLAB}/-/tree/main/doc", {}, (GITLAB, "main", ["doc"])),
            ("git", f"{GITLAB}/-/blob/main/a.md", {}, (GITLAB, "main", ["a.md"])),
            ("git", f"{GITLAB}/tree/main/doc", {}, (GITLAB, "main", ["doc"])),
            # What the configuration says itself wins over the link.
            ("git", f"{GITHUB}/tree/main", {"ref": "v2"}, (GITHUB, "v2", None)),
            (
                "git",
                f"{GITHUB}/tree/feature/docs/guide",
                {"ref": "feature/docs"},
                (GITHUB, "feature/docs", ["guide"]),
            ),
            (
                "url",
                f"{GITHUB}/tree/main/guide",
                {"paths": ["api/", "cli.md"]},
                (GITHUB, "main", ["guide/api", "guide/cli.md"]),
            ),
            (
                "url",
                blob,
                {"paths": ["README.md"]},
                (GITHUB, "main", ["guide/api.md", "README.md"]),
            ),
            ("url", f"{GITHUB}/blob/HEAD/a.md", {}, (GITHUB, "HEAD", ["a.md"])),
            ("url", GITHUB, {}, (GITHUB, None, None)),
            ("url", f"{GITHUB}.git", {}, (f"{GITHUB}.git", None, None)),
            ("url", f"{GITHUB}/?tab=readme#readme", {}, (GITHUB, None, None)),
        ):
            with self.subTest(location=location, fields=fields):
                source = self.source(kind, location, **fields)
                self.assertEqual(source["type"], "git")
                self.assertEqual(source["label"], "git source 1")
                self.assertNotIn("problem", source)
                self.assertEqual(
                    (source["location"], source.get("ref"), source.get("paths")),
                    expected,
                )

    def test_other_web_pages_stay_pages(self):
        for location in (
            "https://docs.example.com/guide/tree/main/oak",
            "https://github.com/orgs/team",
            "https://github.com/security/advanced-security",
            "https://github.com/resources/articles",
            "https://github.com/team/docs/wiki",
            "https://github.com/team/docs/raw/main/spec.txt",
            GITLAB,
        ):
            with self.subTest(location=location):
                source = self.source("url", location)
                self.assertEqual(
                    source,
                    {"type": "url", "location": location, "label": "url source 1"},
                )

    def test_the_copy_that_check_got_for_a_branch_with_a_slash_is_used(self):
        link = f"{GITHUB}/tree/release/1.2/docs"
        source = self.source("url", link)
        self.assertEqual((source["ref"], source["paths"]), ("release", ["1.2/docs"]))
        docs_sources.add_fetch_command(source, self.repo, self.home)
        # --check finds the branch release/1.2, and its command gets this copy.
        checked = {**source, "ref": "release/1.2", "paths": ["docs"]}
        docs_sources.add_fetch_command(checked, self.repo, self.home)
        self.assertNotEqual(checked["copy"], source["copy"])
        (Path(checked["copy"]) / ".git").mkdir(parents=True)
        (Path(checked["copy"]) / ".git/index").write_text("")
        # A search without the network uses it.
        found = self.source("url", link)
        docs_sources.add_fetch_command(found, self.repo, self.home)
        self.assertEqual(found, checked)


class AddressTests(SourceCase):
    def test_a_malformed_address_is_a_problem_of_that_source_only(self):
        (self.repo / "guide").mkdir()
        bad = [
            ("url", "docs.example.com"),
            ("url", "htps://docs.example.com"),
            ("url", "https://docs exmple.com"),
            ("url", "https://docs.example.com:port/"),
            ("url", "https://[docs"),
            ("url", "the wiki"),
            ("url", "file:///etc/hostname"),
            ("url", "http://127.0.0.1%3a8080/"),
            ("url", "http://%5B%3A%3A1%5D/"),
            ("git", "http://127.0.0.1%3A8080/docs.git"),
            ("git", "the wiki"),
            ("git", "ftp://example.com/docs.git"),
            ("git", "ext::sh"),
            ("git", "ssh://git@example.com:team/docs.git"),
            ("git", "ssh://-oProxyCommand=x/docs.git"),
            ("git", "ssh://my host/docs.git"),
            ("git", "https://example.com/my docs.git"),
        ]
        result = self.resolve(
            {"type": "path", "location": "guide"},
            *({"type": kind, "location": location} for kind, location in bad),
        )
        self.assertTrue(result["ok"])
        good, *others = result["sources"]
        self.assertNotIn("problem", good)
        for (kind, location), source in zip(bad, others, strict=True):
            with self.subTest(location=location):
                expected = "web address" if kind == "url" else "repository address"
                self.assertIn(expected, source["problem"])
                # The search names the problem instead of a command that fails.
                docs_sources.add_fetch_command(source, self.repo, self.home)
                self.assertNotIn("fetch_command", source)

    def test_repository_addresses_that_git_accepts_have_no_problem(self):
        self.config = self.home  # a project's file names no folder outside of it
        for location in (
            "http://git.example.com:8080/docs.git",
            "ssh://git@example.com:2222/docs.git",
            "git@example.com:team/docs.git",
            "work-host:team/docs@v2.git",
            "file:///srv/docs.git",
            "file:///srv/my docs.git",
            "git@example.com:my docs.git",
            "ssh://git@example.com/my docs.git",
        ):
            with self.subTest(location=location):
                source = self.source("git", location)
                self.assertNotIn("problem", source)
                self.assertNotIn("path", source)

    def test_owner_and_name_is_a_folder_or_a_problem_with_the_full_address(self):
        problem = self.source("git", "team/docs")["problem"]
        self.assertIn("use https://github.com/team/docs", problem)
        (self.repo / "team/docs/.git").mkdir(parents=True)
        source = self.source("git", "team/docs")
        self.assertEqual(source["path"], str(self.repo / "team/docs"))
        self.assertNotIn("problem", source)

    def test_secrets_and_options_refuse_the_file_without_repeating_them(self):
        token = "ghp_" + "hunter2x" * 4
        for source in (
            {"type": "url", "location": f"https://docs.example.com/?q={token}"},
            {"type": "url", "location": f"https://docs.example.com/{token}/a"},
            {"type": "url", "location": "https://docs.example.com/?a=1&token=hunter2"},
            {"type": "url", "location": "https://docs.example.com/#api_key=hunter2"},
            {"type": "url", "location": "https://x.example/a?X-Signature=hunter2"},
            {"type": "url", "location": "https://x.example/a?X-Amz-Credential=hunter2"},
            {"type": "url", "location": "https://x.example/a?jwt=hunter2"},
            {"type": "url", "location": "https://x.example/a?pwd=hunter2"},
            {"type": "url", "location": "https://x.example/a;token=hunter2"},
            {"type": "url", "location": f"https://x.example/?key={'hunter2x' * 4}"},
            {
                "type": "url",
                "location": f"https://x.example/?a=1&auth={'hunter2x' * 4}",
            },
            {"type": "url", "location": f"{GITHUB}/blob/main/a.md?token=hunter2"},
            {"type": "git", "location": "user:hunter2@example.com/docs.git"},
            {"type": "git", "location": "https://user:hunter2/x@example.com/docs"},
            {"type": "git", "location": " --upload-pack=hunter2"},
            {"type": "git", "location": GITHUB, "ref": "--upload-pack=hunter2"},
            {"type": "url", "location": f"{GITHUB}/tree/--upload-pack=hunter2"},
            {"type": "path", "location": "-hunter2"},
        ):
            with self.subTest(source=source):
                result = self.resolve({"type": "path", "location": "."}, source)
                self.assertFalse(result["ok"])
                self.assertEqual(result["sources"], [])
                self.assertIn("sources[1]", result["errors"][0])
                self.assertNotIn("hunter2", json.dumps(result))

    def test_ordinary_addresses_are_not_taken_for_secrets(self):
        for location in (
            "https://docs.example.com:8080/@scope/pkg",
            "https://docs.example.com/auth#api-key",
            "https://docs.example.com/search?q=token",
            "https://docs.example.com/hf_hub/index.html",
            "https://docs.example.com/list?pageToken=2",
            "https://docs.example.com/list?next_token=a1",
            "https://docs.example.com/?auth=oauth2&key=rules",
            "https://docs.example.com/?key=getting-started-with-the-api&page=2",
        ):
            with self.subTest(location=location):
                self.assertNotIn("problem", self.source("url", location))


class LocalSourceTests(SourceCase):
    def test_a_local_git_folder_gets_a_path_like_a_path_source(self):
        self.config = self.home
        (self.tmp / "docs/.git").mkdir(parents=True)
        (self.tmp / "docs/api.md").write_text("")
        (self.home / "guide.git").mkdir()
        (self.home / "guide.git/HEAD").write_text("")
        (self.repo / "plain").mkdir()
        for location, fields, path, problem in (
            ("../docs", {}, "docs", None),
            (str(self.tmp / "docs"), {"paths": ["api.md"]}, "docs", None),
            ("../docs", {"paths": ["x.md"]}, "docs", "not found in it: x.md"),
            # These files are in a revision that the folder does not show.
            ("../docs", {"paths": ["x.md"], "ref": "v1"}, "docs", None),
            ("~/guide.git", {"paths": ["x.md"]}, "home/guide.git", None),
            ("../gone", {}, "gone", "folder or file not found"),
            (
                "plain",
                {},
                "repo/plain",
                "not a Git repository; use type 'path' for an ordinary folder",
            ),
        ):
            with self.subTest(location=location, fields=fields):
                source = self.source("git", location, **fields)
                self.assertEqual(source["path"], str(self.tmp / path))
                self.assertEqual(source.get("problem"), problem)

    def test_focus_paths_can_be_patterns(self):
        (self.repo / "docs/api").mkdir(parents=True)
        (self.repo / "docs/api/errors.md").write_text("")
        (self.repo / "docs/[id].md").write_text("")
        (self.tmp / "outside").mkdir()
        (self.tmp / "outside/private.md").write_text("")
        (self.repo / "docs/link").symlink_to(self.tmp / "outside")
        for paths, missing in (
            (["docs/*.md"], None),
            (["docs/**/*.md", "docs/api/error?.md"], None),
            (["docs/[id].md"], None),
            (["*.md", "docs/api", "docs/**/*.rst"], "*.md, docs/**/*.rst"),
            (["/nowhere/*.md"], "/nowhere/*.md"),
            # A leading / starts at the source, as for websites and repositories.
            (["/docs/api"], None),
            ([str(self.tmp / "outside")], str(self.tmp / "outside")),
            (["docs/link", "docs/link/*.md"], "docs/link, docs/link/*.md"),
        ):
            with self.subTest(paths=paths):
                problem = missing and f"not found in it: {missing}"
                source = self.source("path", ".", paths=paths)
                self.assertEqual(source.get("problem"), problem)

    def test_office_files_get_a_hint(self):
        (self.repo / "specs").mkdir()
        (self.repo / "specs/rules.DOCX").write_text("")
        for location, expected in (("specs", True), (".", True), ("specs/x", False)):
            with self.subTest(location=location):
                (self.repo / "specs/x").mkdir(exist_ok=True)
                hint = self.source("path", location).get("hint", "")
                self.assertEqual("Word or Excel" in hint, expected)
        hint = self.source("url", "https://docs.example.com/rules.xlsx")["hint"]
        self.assertIn("grep does not see them, docs_search.py does", hint)


class PdfHintTests(SourceCase):
    def test_a_pdf_in_an_address_focus_path_or_folder_gives_a_hint(self):
        self.stub("pdftotext", "")
        (self.repo / "docs/deep").mkdir(parents=True)
        (self.repo / "docs/deep/Rules.PDF").write_text("")
        (self.repo / "notes").mkdir()
        (self.repo / "notes/a.pdf.md").write_text("")
        (self.repo / "notes/node_modules").mkdir()
        (self.repo / "notes/node_modules/x.pdf").write_text("")
        for kind, location, fields, expected in (
            ("url", "https://docs.example.com/spec.pdf?download=1", {}, True),
            ("url", "https://docs.example.com/pdf", {}, False),
            ("url", f"{GITHUB}/blob/main/spec.pdf", {}, True),
            ("git", GITHUB, {"paths": ["guide/*.pdf"]}, True),
            ("git", GITHUB, {}, False),
            ("path", "docs", {}, True),
            ("path", ".", {"paths": ["docs/*"]}, True),
            ("path", ".", {"paths": ["notes"]}, False),
        ):
            with self.subTest(location=location, fields=fields):
                source = self.source(kind, location, **fields)
                self.assertEqual("hint" in source, expected)
                self.assertNotIn("problem", source)
                if expected:
                    self.assertIn("docs_search.py and pdftotext do", source["hint"])

    def test_the_listing_of_a_folder_is_bounded(self):
        for number in range(3):
            (self.repo / f"{number}.pdf").write_text("")
        with mock.patch.object(docs_sources, "MAX_LISTED", 0):
            self.assertNotIn("hint", self.source("path", "."))

    def test_the_hint_names_the_package_when_the_reader_is_missing(self):
        os.environ["PATH"] = str(self.tmp / "nothing")
        source = self.source("url", "https://docs.example.com/spec.pdf")
        self.assertIn("poppler-utils with apt, poppler with pacman", source["hint"])
        self.assertNotIn("problem", source)


class GitCheckTests(SourceCase):
    def setUp(self):
        super().setUp()
        self.config = self.home  # a project's file names no folder outside of it
        self.docs = self.tmp / "docs"
        self.docs.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("commit", "-q", "--allow-empty", "-m", "one")
        self.first = self.git("rev-parse", "HEAD")
        self.git("tag", "-a", "v1", "-m", "v1")
        self.git("branch", "feature/docs")
        self.git("update-ref", "refs/remotes/origin/old", "HEAD")
        self.git("commit", "-q", "--allow-empty", "-m", "two")
        self.head = self.git("rev-parse", "HEAD")
        self.git("branch", "v1")  # git fetch and git show also prefer the tag
        self.address = f"file://{self.docs}"

    def git(self, *args, cwd=None):
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
        proc = subprocess.run(
            ["git", *identity, "-c", "commit.gpgsign=false", *args],
            cwd=cwd or self.docs,
            capture_output=True,
            text=True,
            check=True,
        )
        return proc.stdout.strip()

    def test_the_commit_of_the_ref_is_the_revision(self):
        for location in (self.address, "../docs"):
            for fields, revision in (
                ({}, self.head),
                ({"ref": "main"}, self.head),
                ({"ref": "v1"}, self.first),
                ({"ref": "feature/docs"}, self.first),
                ({"ref": "HEAD"}, self.head),
                ({"ref": "refs/heads/main"}, self.head),
                ({"ref": "refs/tags/v1"}, self.first),
                ({"ref": "origin/old"}, self.first),
            ):
                with self.subTest(location=location, fields=fields):
                    source = self.check("git", location, **fields)
                    self.assertEqual(source.get("problem"), None)
                    self.assertEqual(source["revision"], revision)

    def test_a_missing_ref_or_repository_is_a_problem_but_a_commit_id_is_not(self):
        source = self.check("git", self.address, ref="nope", paths=["docs/a.md"])
        self.assertEqual(source["problem"], "no branch or tag named nope")
        self.assertEqual(source["paths"], ["docs/a.md"])
        source = self.check("git", self.address, ref=self.first)
        self.assertNotIn("problem", source)
        self.assertNotIn("revision", source)
        # git fetch does not take a shortened one.
        source = self.check("git", self.address, ref=self.first[:7])
        self.assertEqual(
            source["problem"],
            f"no branch or tag named {self.first[:7]}; "
            "Git gets a commit only by its full ID",
        )

        source = self.check("git", f"{self.address}-gone")
        self.assertIn("repository not found or no access: ", source["problem"])
        self.assertIn("docs-gone", source["problem"])
        empty = self.tmp / "empty"
        empty.mkdir()
        self.git("init", "-q", cwd=empty)
        self.assertIn("no default branch", self.check("git", "../empty")["problem"])

    def test_a_branch_with_a_slash_in_a_copied_link_is_found(self):
        listing = f"{self.head}\tHEAD\n{self.first}\trefs/heads/feature/docs\n"
        answer = subprocess.CompletedProcess([], 0, listing, "")
        for tail, fields, expected in (
            ("tree/feature/docs", {}, None),
            ("tree/feature/docs/guide/api", {}, ["guide/api"]),
            ("tree/feature/docs", {"paths": ["a.md", "b"]}, ["a.md", "b"]),
            ("blob/feature/docs/a.md", {}, ["a.md"]),
            ("blob/feature/docs/a.md", {"paths": ["b/c.md"]}, ["a.md", "b/c.md"]),
        ):
            with self.subTest(tail=tail, fields=fields):
                with mock.patch.object(docs_sources, "_run_git", return_value=answer):
                    source = self.check("url", f"{GITHUB}/{tail}", **fields)
                self.assertEqual(source.get("problem"), None)
                self.assertEqual(source["ref"], "feature/docs")
                self.assertEqual(source["revision"], self.first)
                self.assertEqual(source.get("paths"), expected)

    def test_the_repository_of_the_current_folder_has_no_influence(self):
        self.git("init", "-q", cwd=self.repo)
        self.git("config", "url./nowhere/.insteadOf", "file://", cwd=self.repo)
        self.resolve({"type": "git", "location": self.address})
        for env in ({}, {"GIT_DIR": str(self.repo / ".git")}):
            with self.subTest(env=env):
                proc = subprocess.run(
                    [sys.executable, "-B", str(SCRIPT), "--check"],
                    cwd=self.repo,
                    env={**os.environ, **env},
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                (source,) = json.loads(proc.stdout)["sources"]
                self.assertEqual(source.get("revision"), self.head, source)

    def test_ssh_runs_in_batch_mode_with_the_command_of_the_user(self):
        log = self.tmp / "log"
        script = f"""echo "$0 $*" > '{log}'; echo "Permission denied" >&2; exit 255"""
        self.stub("ssh", script)
        path = self.stub("my-ssh", script)
        other = shlex.quote(str(path))
        settings = self.home / ".gitconfig"
        for env, config, expected in (
            ({}, "", "/ssh -oBatchMode=yes "),
            ({}, f"[core]\nsshCommand = {other} -i key\n", "/my-ssh -i key -oBatch"),
            ({"GIT_SSH_COMMAND": f"{other} -v"}, "", "/my-ssh -v -oBatchMode=yes "),
            ({"GIT_SSH": str(path)}, "", "/my-ssh -oBatchMode=yes "),
        ):
            with self.subTest(env=env, config=config):
                settings.write_text(config)
                with mock.patch.dict(os.environ, env):
                    source = self.check("git", "git@example.invalid:team/docs.git")
                self.assertIn(expected, log.read_text())
                self.assertEqual(
                    source["problem"],
                    "repository not found or no access: Permission denied",
                )

    def test_the_problem_names_the_failure_and_not_a_banner(self):
        denied = "git@example.invalid: Permission denied (publickey)."
        for lines, expected in (
            (["** WARNING: not a post-quantum key exchange.", denied], denied),
            (["*****", "* Authorized users only *", "*****", denied], denied),
            (['Load key "/dev/null": invalid format', denied], denied),
            (["remote: ERROR: No such project.", "remote:", "remote: ==="], "No such"),
        ):
            with self.subTest(lines=lines):
                self.stub("ssh", f"printf '%s\\n' {shlex.join(lines)} >&2; exit 255")
                source = self.check("git", "git@example.invalid:team/docs.git")
                start = "repository not found or no access: "
                self.assertIn(start + expected, source["problem"])
        # Over HTTP, the reason comes first.
        errors = "remote: Not found.\nfatal: repository 'https://x/' not found\n"
        self.assertEqual(docs_sources._git_message(errors), "Not found.")
        self.assertEqual(docs_sources._git_message(""), "no message")
        self.assertEqual(docs_sources._git_message("fatal: a\x1b[2Jb"), "a [2Jb")

    def test_git_gets_no_way_to_ask_and_no_other_transport(self):
        log = self.tmp / "log"
        self.stub(
            "git",
            f"""env > '{log}'; echo "$*" >> '{log}'; """
            "echo \"fatal: no Password for 'https://hunter2@example.com'\" >&2; exit 128",
        )
        os.environ.update(GIT_ASKPASS="/bin/ask", DOCS_TOKEN="hunter3")
        source = self.check("git", GITHUB, ref="main", auth_env="DOCS_TOKEN")
        text = log.read_text()
        for line in (
            "GIT_TERMINAL_PROMPT=0",
            "GIT_ASKPASS=",
            "SSH_ASKPASS_REQUIRE=never",
            "GIT_ALLOW_PROTOCOL=https:http:ssh:file",
            "-c credential.interactive=false -c http.followRedirects=false "
            f"ls-remote -- {GITHUB}",
        ):
            self.assertIn(line, text.splitlines())
        self.assertNotIn("hunter", source["problem"])
        # Git uses its own login; the token is only for websites.
        self.assertNotIn("token", source["problem"])
        self.assertEqual(source["hint"], docs_sources.NOT_FOR_GIT)
        del os.environ["DOCS_TOKEN"]
        source = self.source("git", GITHUB, auth_env="DOCS_TOKEN")
        self.assertEqual(
            (source.get("problem"), source["hint"]), (None, docs_sources.NOT_FOR_GIT)
        )

    def silent_git(self):
        """Stub a Git that never answers; return the file for its helper's process ID."""
        pid = self.tmp / "pid"
        self.stub(
            "git", f"sleep 60 & echo $! > '{pid}.new'; mv '{pid}.new' '{pid}'; wait"
        )
        return pid

    def wait_for(self, condition, message):
        deadline = time.monotonic() + 20
        while not condition():
            if time.monotonic() > deadline:
                self.fail(message)
            time.sleep(0.02)

    def assert_helper_ends(self, pid):
        stat = Path("/proc") / pid.read_text().strip() / "stat"

        def ended():
            try:
                return stat.read_text().rpartition(")")[2].split()[0] == "Z"
            except OSError:
                return True

        self.wait_for(ended, "the helper of Git still runs")

    def test_a_silent_git_is_stopped_with_its_helpers(self):
        pid = self.silent_git()
        began = time.monotonic()
        with mock.patch.object(docs_sources, "GIT_SECONDS", 0.5):
            source = self.check("git", GITHUB)
        self.assertLess(time.monotonic() - began, 20)
        self.assertEqual(source["problem"], "cannot be read: no answer in time")
        self.assert_helper_ends(pid)

    def test_a_stopped_check_returns_at_once_and_leaves_no_git_behind(self):
        pid = self.silent_git()
        self.resolve({"type": "git", "location": GITHUB})
        # A test run in the background can pass on an ignored Ctrl-C.
        code = (
            "import signal, docs_sources\n"
            "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
            "docs_sources.GIT_STOP_SECONDS = 3\n"
            "docs_sources.main(['--check'])\n"
        )
        for stop in (signal.SIGINT, signal.SIGKILL):
            with self.subTest(stop=stop):
                pid.unlink(missing_ok=True)
                proc = subprocess.Popen(
                    [sys.executable, "-B", "-c", code],
                    cwd=self.repo,
                    env={**os.environ, "PYTHONPATH": str(SKILL_DIR)},
                    stderr=subprocess.PIPE,
                    text=True,
                )
                self.wait_for(pid.exists, "Git was not started")
                began = time.monotonic()
                proc.send_signal(stop)
                errors = proc.communicate(timeout=20)[1]
                self.assertLess(time.monotonic() - began, 2)
                self.assertEqual(errors, "")
                self.assert_helper_ends(pid)

    def test_missing_git_is_named(self):
        tools = self.tmp / "tools"
        tools.mkdir()
        (tools / "timeout").symlink_to(shutil.which("timeout"))
        os.environ["PATH"] = str(tools)
        self.assertEqual(
            self.check("git", GITHUB)["problem"],
            "cannot be checked: git is not installed",
        )


class Pages(http.server.BaseHTTPRequestHandler):
    """A documentation site; `asked` holds the requests, `done` ends slow answers."""

    asked: list[tuple[str, dict[str, str]]]
    done: threading.Event

    def do_GET(self):
        self.asked.append((self.path, dict(self.headers)))
        port = self.server.server_address[1]
        moved = {
            "/stay": f"http://127.0.0.1:{port}/page",
            "/away": f"http://localhost:{port}/page",
            "/file": "file:///etc/hostname",
            "/ftp": f"ftp://127.0.0.1:{port}/page",
        }
        if self.path in ("/drip", "/slow/llms.txt"):
            # Every single read succeeds, but the answer never ends.
            self.wfile.write(b"HTTP/1.0 200 OK\r\n")
            while not self.done.wait(0.05):
                self.wfile.write(b"X-Wait: 1\r\n")
        elif self.path in moved:
            self.answer(302, "text/html", Location=moved[self.path])
        elif self.path in ("/missing", "/llms.txt"):
            self.answer(404, "text/html")
        elif self.path in ("/guide/llms.txt", "/html/llms.txt"):
            kind = "text/plain" if self.path[1] == "g" else "text/html"
            self.answer(200, kind, b"# Pages")
        elif self.path == "/refused":
            self.answer(403, "text/html")
        elif self.path == "/spec":
            self.answer(200, "application/pdf")
        elif self.path == "/download":
            self.answer(200, "application/octet-stream", b"%PDF-1.7 ...")
        else:
            self.answer(200, "text/html; charset=utf-8", b"<p>Rules</p>")

    def answer(self, status, kind, body=b"", **headers):
        self.send_response(status)
        for name, value in {"Content-Type": kind, **headers}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


class UrlCheckTests(SourceCase):
    def setUp(self):
        super().setUp()
        self.config = self.home  # a project's file names no site of this computer
        self.pages = type("P", (Pages,), {"asked": [], "done": threading.Event()})
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self.pages)
        server.daemon_threads = True
        # A client that gave up closes its connection; that is no test failure.
        server.handle_error = lambda *args: None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.pages.done.set)
        self.site = f"http://127.0.0.1:{server.server_address[1]}"

    def test_a_page_that_answers_gets_its_content_type(self):
        for page, expected in (
            ("page", {"content_type": "text/html"}),
            ("stay", {"content_type": "text/html"}),
            ("away", {"content_type": "text/html", "redirected_to": "localhost"}),
        ):
            with self.subTest(page=page):
                source = self.check("url", f"{self.site}/{page}")
                self.assertEqual(
                    {k: source[k] for k in set(source) - {"type", "location", "label"}},
                    expected,
                )

    def test_the_sites_own_list_of_pages_is_named(self):
        for page, expected in (
            ("guide/", f"{self.site}/guide/llms.txt"),
            ("html/", None),  # this site answers everything with a page
            ("slow/", None),
        ):
            with (
                self.subTest(page=page),
                mock.patch.object(docs_sources, "LIST_SECONDS", 0.5),
            ):
                source = self.check("url", f"{self.site}/{page}")
                self.assertEqual(source.get("index"), expected)
                self.assertNotIn("problem", source)

    def test_a_pdf_is_recognized_by_type_or_content(self):
        for page in ("spec", "download"):
            with self.subTest(page=page):
                source = self.check("url", f"{self.site}/{page}")
                self.assertIn("contains PDF files", source["hint"])
                self.assertNotIn("problem", source)

    def test_failures_are_problems(self):
        closed = http.server.HTTPServer(("127.0.0.1", 0), Pages)
        port = closed.server_address[1]
        closed.server_close()
        for location, expected in (
            (f"{self.site}/missing", "cannot be read: HTTP 404"),
            (f"{self.site}/file", "cannot be read: HTTP 302"),
            (f"{self.site}/ftp", "cannot be read: unknown url type: ftp"),
            (f"http://127.0.0.1:{port}/", "Connection refused"),
            (f"http://{'x' * 70}.invalid/", "cannot be read: "),
        ):
            with self.subTest(location=location):
                source = self.check("url", location)
                self.assertIn(expected, source["problem"])
                self.assertNotIn("content_type", source)

    def test_a_refused_request_does_not_make_the_page_unreachable(self):
        problem = self.check("url", f"{self.site}/refused")["problem"]
        self.assertIn("HTTP 403; the server refused this simple request", problem)
        self.assertIn("try the page once with the normal reading tools", problem)
        self.assertNotIn(
            "refused", self.check("url", f"{self.site}/missing")["problem"]
        )

    def test_the_time_limit_covers_the_whole_answer(self):
        began = time.monotonic()
        with mock.patch.object(docs_sources, "URL_SECONDS", 0.5):
            source = self.check("url", f"{self.site}/drip")
        self.assertLess(time.monotonic() - began, 10)
        self.assertEqual(source["problem"], "cannot be read: no answer in time")

    def test_the_request_has_no_credentials_and_an_encoded_address(self):
        os.environ["DOCS_TOKEN"] = "hunter2"
        address = f"{self.site}/råd%20om/api?q=ö".replace("//", "//reader@")
        source = self.check("url", address, auth_env="DOCS_TOKEN")
        self.assertNotIn("problem", source)
        (path, headers), *lists = self.pages.asked
        self.assertEqual(
            {path for path, _ in lists}, {"/r%C3%A5d%20om/llms.txt", "/llms.txt"}
        )
        self.assertEqual(path, "/r%C3%A5d%20om/api?q=%C3%B6")
        self.assertNotIn("Authorization", headers)
        self.assertNotIn("hunter2", str(headers))
        source = self.check("url", f"{self.site}/missing", auth_env="DOCS_TOKEN")
        self.assertIn("(tried without the token in DOCS_TOKEN)", source["problem"])


class Moved(http.server.BaseHTTPRequestHandler):
    """A server of repositories: the first part of an address says where it leads.

    It is a proxy too, so that a command can ask it for the name of a foreign host.
    """

    asked: list[str]
    root: Path

    def do_GET(self):
        host = self.headers["Host"]
        path = re.sub(r"^http://[^/]+", "", self.path)  # as a proxy gets it
        asked = f"{host.partition(':')[0]}{path}"
        self.asked.append(asked)
        inside = f"http://127.0.0.1:{self.server.server_address[1]}"
        first, _, rest = path[1:].partition("/")
        there = {
            "old": f"http://{host}/{rest}",  # as after a new name
            "inside": f"{inside}/{rest}",
            "chain": f"http://{host}/inside/{rest}",
            "file": f"file://{self.root}/{rest}",
        }.get(first)
        # later2 gives two normal answers, of which the first one is for our question.
        if later := re.fullmatch(r"later(\d?)", first):
            path = f"/{rest}"
            if self.asked.count(asked) > int(later[1] or 1):
                there = f"{inside}{path}"
        file = self.root / path.partition("?")[0][1:]
        if not there and "?service=" in path:
            return self.answer_git(path)
        self.send_response(302 if there else 200 if file.is_file() else 404)
        if there:
            self.send_header("Location", there)
        kind = "text/html" if path == "/page" else "text/plain"
        self.send_header("Content-Type", kind)
        self.end_headers()
        if not there and file.is_file():
            self.wfile.write(file.read_bytes())

    def do_POST(self):
        path = re.sub(r"^http://[^/]+", "", self.path)
        self.answer_git(re.sub(r"^/later\d?/", "/", path))

    def answer_git(self, path):
        name, _, query = path.partition("?")
        env = os.environ | {
            "GIT_PROJECT_ROOT": str(self.root),
            "GIT_HTTP_EXPORT_ALL": "1",
            "GIT_PROTOCOL": self.headers["Git-Protocol"] or "",
            "PATH_INFO": name,
            "QUERY_STRING": query,
            "REQUEST_METHOD": self.command,
            "CONTENT_TYPE": self.headers["Content-Type"] or "",
            "HTTP_CONTENT_ENCODING": self.headers["Content-Encoding"] or "",
        }
        done = subprocess.run(
            ["git", "http-backend"],
            env=env,
            input=self.rfile.read(int(self.headers["Content-Length"] or 0)),
            capture_output=True,
            check=False,
        )
        self.wfile.write(b"HTTP/1.0 200 OK\r\n" + done.stdout)

    def log_message(self, format, *args):
        pass


class OddRedirectTests(unittest.TestCase):
    """What http.client would do with an address that a server answers."""

    def setUp(self):
        self.names = {}  # of a DNS server, which knows nothing else
        patcher = mock.patch.object(docs_sources.socket, "getaddrinfo", self.ask)
        patcher.start()
        self.addCleanup(patcher.stop)

    def ask(self, host, *_):
        if host not in self.names:
            raise OSError("no such name")
        return [(0, 0, 0, "", (address, 0)) for address in self.names[host]]

    def follow(self, location, asked="https://docs.example.com/a/b"):
        """Return the host to which urllib goes on, or nothing."""
        handler, headers = docs_sources.NotNearby(), Message()
        handler.parent = mock.Mock()
        # As http.client reads a header.
        headers["Location"] = location.encode().decode("latin-1")
        request = urllib.request.Request(asked)
        request.timeout = 1
        try:
            handler.http_error_302(request, io.BytesIO(), 302, "Found", headers)
        except docs_sources.CheckError as exc:
            self.assertIn("not read: it leads to an address", str(exc))
            handler.parent.open.assert_not_called()
            return None
        return handler.parent.open.call_args[0][0].host

    def test_no_way_to_write_this_computer_gets_through(self):
        for location in (
            "http://127.0.0.1:+8080/admin",
            "http://127.0.0.1:4_0115/admin",
            "http://127.0.0.1:%208080/admin",
            "http://127.0.0.1:８080/",
            "http://127.0.0.1:99999/",
            "http://127.0.0.1%3a8080/",
            "http://127.0.0.1%3A8080/",
            "http://%5B%3A%3A1%5D/",
            "http://%31%32%37.0.0.1/",
            "http://localhost%2e/",
            "http://localhost%2f/",
            "http://127.0.0.1%C2%A0/",  # older systems leave out the space
            "http://[::1%251]/",
            "http://[fd00:ec2::254%251]/",
            "http://１２７。0。0。1/",
            "http://ⓛⓞⓒⓐⓛⓗⓞⓢⓣ/",
            "http://user@localhost./",
            "http://docs.example.com\\@127.0.0.1/",
            "http://127.0.0.\t1/",
            "\x01 HTTP://LOCALHOST/",
            "//localhost/",
            "http:///localhost/",
            *(f"http://{name}/" for name in docs_sources.NEARBY_NAMES),
            "http://a.localhost.localdomain/",
        ):
            with self.subTest(location=location):
                self.assertIsNone(self.follow(location))

    def test_other_redirects_are_followed(self):
        for location, host in (
            ("http://git.example.com:8080/x.git", "git.example.com:8080"),
            ("https://bücher.example/", "bücher.example"),
            ("https://xn--bcher-kva.example/", "xn--bcher-kva.example"),
            ("https://%67it.example%2ecom/", "git.example.com"),
            ("//my_docs.example.com", "my_docs.example.com"),
            ("http://[2001:db8::1]:80/", "[2001:db8::1]:80"),
            ("/\\localhost/", "docs.example.com"),
            ("/a b", "docs.example.com"),
            ("../c", "docs.example.com"),
        ):
            with self.subTest(location=location):
                self.assertEqual(self.follow(location), host)
        # Somebody who names this computer may be sent on there.
        here = self.follow("http://127.0.0.1:81/", asked="http://localhost/")
        self.assertEqual(here, "127.0.0.1:81")

    def test_a_name_whose_dns_entry_is_this_computer_does_not_get_through(self):
        self.names = {
            "one.example.com": ["192.0.2.1", "127.0.0.1"],
            "six.example.com": ["::1"],
            "link.example.com": ["fe80::1%2"],
            "cloud.example.com": ["169.254.169.254"],
            "own.example.com": ["127.0.0.2"],
            "far.example.com": ["192.0.2.1", "2001:db8::1"],
        }
        for name in ("one", "six", "link", "cloud", "%6fne"):
            with self.subTest(name=name):
                self.assertIsNone(self.follow(f"http://{name}.example.com:81/"))
        found = self.follow("http://far.example.com/")
        self.assertEqual(found, "far.example.com")
        # The source itself has a name for this computer, and the user knows it.
        found = self.follow("http://own.example.com/", "http://one.example.com/")
        self.assertEqual(found, "own.example.com")


class RedirectTests(SourceCase):
    """In these tests `localhost` stands for a foreign host, 127.0.0.1 for this one."""

    def setUp(self):
        super().setUp()
        self.config = self.home
        self.served = self.tmp / "www/docs.git"
        init = ["git", "init", "-q", "--bare", "-b", "main", str(self.served)]
        subprocess.run(init, check=True)
        for name in ("allowFilter", "allowAnySHA1InWant"):
            self.git("config", f"uploadpack.{name}", "true")
        self.commit = self.save("Hello")
        members = {"asked": [], "root": self.tmp / "www"}
        self.pages = type("M", (Moved,), members)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self.pages)
        server.daemon_threads = True
        server.handle_error = lambda *args: None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.site = f"http://localhost:{server.server_address[1]}"
        patcher = mock.patch.object(
            docs_sources, "_nearby", lambda url: "127.0.0.1" in url
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        docs_sources.git_address.cache_clear()
        self.addCleanup(docs_sources.git_address.cache_clear)

    def git(self, *args):
        """Run Git in the repository that is served, whose files are in `files`."""
        where = (f"--git-dir={self.served}", f"--work-tree={self.tmp / 'files'}")
        author = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
        return subprocess.run(
            ["git", *where, *author, *args],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def save(self, text):
        for name in ("docs/page", "skill/SKILL.md", "other"):
            file = self.tmp / "files" / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(f"{text} {name}\n")
        self.git("add", "-A", str(self.tmp / "files"))
        self.git("commit", "-q", "-m", text)
        return self.git("rev-parse", "HEAD")

    def inside(self):
        return [name for name in self.pages.asked if name.startswith("127.0.0.1")]

    def test_a_repository_that_moved_is_found(self):
        for way in ("", "old/", "old/old/"):
            with self.subTest(way=way):
                source = self.check("git", f"{self.site}/{way}docs.git")
                self.assertNotIn("problem", source)
                self.assertRegex(source["revision"], r"^[0-9a-f]{40}$")

    def test_no_repository_leads_to_this_computer(self):
        for way in ("inside", "old/inside", "chain"):
            with self.subTest(way=way):
                source = self.check("git", f"{self.site}/{way}/docs.git")
                self.assertIn("address of this computer", source["problem"])
                self.assertNotIn("revision", source)
        self.assertEqual(self.inside(), [])

    def test_git_does_not_follow_a_server_that_answers_it_otherwise(self):
        source = self.check("git", f"{self.site}/later/docs.git")
        self.assertIn("repository not found or no access", source["problem"])
        self.assertEqual(self.inside(), [])

    def test_no_page_leads_to_this_computer(self):
        for way in ("inside", "old/inside", "chain"):
            with self.subTest(way=way):
                source = self.check("url", f"{self.site}/{way}/docs.git/HEAD")
                self.assertIn("address of this computer", source["problem"])
        source = self.check("url", f"{self.site}/old/docs.git/HEAD")
        self.assertNotIn("problem", source)
        self.assertEqual(self.inside(), [])

    def test_a_list_of_pages_that_leads_here_is_only_left_out(self):
        (self.tmp / "www/page").write_text("<p>Hello</p>")
        real = docs_sources._get

        def moved(url):
            return real(url.replace("/llms.txt", "/inside/llms.txt"))

        with mock.patch.object(docs_sources, "_get", moved):
            source = self.check("url", f"{self.site}/page")
        self.assertIn("localhost/inside/llms.txt", self.pages.asked)
        self.assertNotIn("problem", source)
        self.assertNotIn("index", source)
        self.assertEqual(self.inside(), [])

    def test_no_repository_leads_to_a_file_of_this_computer(self):
        source = self.check("git", f"{self.site}/file/docs.git")
        self.assertIn("repository not found or no access", source["problem"])
        self.assertNotIn("revision", source)

    def look(self, address):
        """Look at a source of localhost, and return what the command wrote."""
        text = io.StringIO()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        with (
            mock.patch.object(project_sources, "_prime_agent", return_value=None),
            redirect_stdout(text),
            redirect_stderr(text),
        ):
            args = ["look", address, "--own-address", "--repo", str(self.repo)]
            return project_sources.main(args), text.getvalue()

    def test_no_look_leads_to_this_computer_after_the_first_answer(self):
        code, output = self.look(f"{self.site}/docs.git")
        self.assertEqual(code, 0, output)
        # Git asks for the branches, for the names of all files and for the texts.
        for number in (1, 2, 3):
            with self.subTest(number=number):
                self.pages.asked.clear()
                code, output = self.look(f"{self.site}/later{number}/docs.git")
                self.assertEqual(self.inside(), [])
                self.assertEqual(code, 1, output)
                sent = [name for name in self.pages.asked if "/info/refs?" in name]
                self.assertGreater(len(sent), number)

    def test_no_installation_leads_to_this_computer_after_the_first_answer(self):
        def read(way):
            """Install from a store without the setting that a look leaves there."""
            store = self.tmp / f"store {way}"
            for args in (
                ("init", "-q", str(store)),
                ("-C", str(store), "fetch", "-q", f"file://{self.served}", "HEAD"),
            ):
                subprocess.run(["git", *args], check=True)
            names = ["docs/page", "other", "skill/SKILL.md"]
            address = f"{self.site}/{way}docs.git"
            return source_items.from_repository(
                store, address, self.commit, "skill", names
            )

        self.assertEqual(list(read("").files), ["SKILL.md"])
        self.assertEqual(list(read("old/").files), ["SKILL.md"])
        with self.assertRaises(source_items.Problem):
            read("later/")
        self.assertEqual(self.inside(), [])

    def fetch(self, way, paths=(), name="docs.git", address=""):
        """Run the command for a copy of a foreign host, for which this is the proxy.

        It runs outside of this process, where localhost is this computer.
        """
        python = f'exec {shlex.quote(sys.executable)} -B "$@"'
        self.stub("python3", python)  # one that needs nothing of the real home
        address = address or f"http://docs.example.invalid/{way}{name}"
        fields = {"paths": list(paths)} if paths else {}
        source = self.source("git", address, **fields)
        docs_sources.add_fetch_command(source, self.repo, self.home)
        self.assertEqual(json.dumps(source["fetch_command"])[1:-1].count("\\"), 0)
        done = subprocess.run(
            ["sh", "-c", source["fetch_command"]],
            env=os.environ | {"http_proxy": self.site},
            capture_output=True,
            text=True,
            check=False,
        )
        return done, Path(source["copy"])

    def assert_copied(self, way, paths, text):
        done, copy = self.fetch(way, paths)
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        self.assertEqual(done.stdout.split(), [self.git("rev-parse", "HEAD")])
        self.assertEqual((copy / "docs/page").read_text(), f"{text} docs/page\n")
        self.assertEqual((copy / "other").exists(), not paths)
        # The cleaner takes the first address as the one that the user gave.
        config = (copy / ".git/config").read_text()
        first = re.search(r"(?m)^\s*url = (.+)$", config)[1]
        self.assertEqual(first, f"http://docs.example.invalid/{way}docs.git")

    def address(self, *args):
        """Return what the option --address prints, and where."""
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = docs_sources.main([*args])
        return code, out.getvalue(), err.getvalue()

    def test_the_option_address_prints_only_where_a_repository_is(self):
        there = f"{self.site}/docs.git\n"
        for way in ("", "old/", "old/old/"):
            found = self.address("--address", f"{self.site}/{way}docs.git")
            self.assertEqual(found, (0, there, ""))
        code, out, err = self.address("--address", f"{self.site}/old/inside/docs.git")
        self.assertEqual((code, out), (1, ""))
        self.assertIn("address of this computer", err)
        # Git's other addresses lead nowhere else, as long as no setting changes them.
        ssh = "x@example.com:my docs"
        self.assertEqual(self.address("--address", ssh), (0, f"{ssh}\n", ""))
        for location, reason in (
            ("-x", "not a repository address"),
            ("--upload-pack=x", "not a repository address"),
            ("http://-x/", "not a repository address"),
            ("-x@example.com:y", "must not start with '-'"),
            ("ext::sh -c x", "not a repository address"),
            ("", "not a repository address"),
        ):
            with self.subTest(location=location):
                code, out, err = self.address(f"--address={location}")
                self.assertEqual((code, out), (1, ""))
                self.assertIn(reason, err)
        self.assertEqual(self.inside(), [])

    def test_only_the_command_for_a_server_asks_first(self):
        source = self.source("git", f"file://{self.served}")
        docs_sources.add_fetch_command(source, self.repo, self.home)
        self.assertIn(" origin HEAD ", source["fetch_command"])
        self.assertNotIn("--address", source["fetch_command"])
        self.assertNotIn("source", source["fetch_command"])
        for address in (
            "HTTPS://example.com/docs.git",
            "git@example.com:team/docs.git",
        ):
            source = self.source("git", address)
            docs_sources.add_fetch_command(source, self.repo, self.home)
            self.assertIn(" source HEAD ", source["fetch_command"])

    def test_an_ssh_address_that_the_settings_turn_into_a_web_address(self):
        """As with url.https://github.com/.insteadOf git@github.com: for a token."""
        settings = self.home / ".gitconfig"
        settings.write_text(
            '[url "http://docs.example.invalid/"]\n'
            "\tinsteadOf = git@docs.example.invalid:\n"
            f'[url "file://{self.served}"]\n'
            "\tinsteadOf = git@docs.example.invalid:my docs.git\n"
        )
        for paths in ([], ["docs"]):
            for way, found in (
                ("inside/", False),
                ("old/inside/", False),
                ("later/", False),
                ("", True),
                ("old/", True),
            ):
                with self.subTest(way=way, paths=paths):
                    self.pages.asked.clear()
                    address = f"git@docs.example.invalid:{way}docs.git"
                    done, copy = self.fetch("", paths, address=address)
                    self.assertEqual(self.inside(), [])
                    self.assertEqual(done.returncode == 0, found, done.stderr)
                    self.assertEqual((copy / "docs/page").exists(), found)
        # A space in the address stays one.
        address = "git@docs.example.invalid:my docs.git"
        done, copy = self.fetch("", address=address)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue((copy / "docs/page").exists())

    def test_the_command_copies_a_repository_that_moved(self):
        for way in ("", "old/", "old/old/"):
            for number, paths in enumerate(([], ["docs"])):
                with self.subTest(way=way, paths=paths):
                    self.assert_copied(way, paths, "Hello")
                    self.save(f"Later {way}{number}")
                    self.assert_copied(way, paths, f"Later {way}{number}")
                    self.save("Hello")

    def test_a_sign_of_the_shell_in_an_address_stays_as_it_is(self):
        (self.served.parent / "d*.git").symlink_to(self.served)
        folder = self.tmp / "files/http:/docs.example.invalid"
        folder.mkdir(parents=True)
        (folder / "docs.git").write_text("Like the address, seen from the copy.")
        self.save("Hello")
        for _ in range(2):
            done, copy = self.fetch("", name="d*.git")
            self.assertEqual(done.returncode, 0, done.stderr)
        config = (copy / ".git/config").read_text()
        self.assertEqual(config.count("url = http://docs.example.invalid/d*.git\n"), 2)

    def test_the_command_renews_a_copy_of_the_older_command(self):
        for way in ("", "old/"):
            for paths in ([], ["docs"]):
                with self.subTest(way=way, paths=paths):
                    source = self.source(
                        *("git", f"http://docs.example.invalid/{way}docs.git"),
                        **({"paths": paths} if paths else {}),
                    )
                    docs_sources.add_fetch_command(source, self.repo, self.home)
                    copy = Path(source["copy"])
                    chosen = copy / ".git/info/sparse-checkout"
                    chosen.parent.mkdir(parents=True)
                    chosen.write_text("/docs\n" if paths else "/*\n")
                    small = ["--filter=blob:none"] if paths else []
                    for args in (
                        ["init", "-q"],
                        ["config", "remote.origin.url", source["location"]],
                        ["config", "core.sparseCheckout", "true"],
                        ["config", "core.sparseCheckoutCone", "false"],
                        ["fetch", "-q", "--depth", "1", *small, "origin", "HEAD"],
                        ["checkout", "-qf", "FETCH_HEAD"],
                    ):
                        subprocess.run(
                            ["git", *args],
                            cwd=copy,
                            env=os.environ | {"http_proxy": self.site},
                            capture_output=True,
                            check=True,
                        )
                    self.assertEqual((copy / "other").exists(), not paths)
                    self.save("New")
                    self.assert_copied(way, paths, "New")
                    self.save("Hello")

    def test_the_command_for_a_copy_does_not_lead_to_this_computer(self):
        for way in ("inside/", "old/inside/", "chain/"):
            with self.subTest(way=way):
                done, copy = self.fetch(way)
                self.assertEqual((done.returncode, done.stdout), (1, ""))
                self.assertIn("leads to an address of this computer", done.stderr)
                self.assertFalse(copy.exists())
                self.assertEqual(self.inside(), [])
        # Git asks once for the commit, and with `paths` once more for the files.
        for way, paths in (("later/", []), ("later/", ["docs"]), ("later2/", ["docs"])):
            with self.subTest(way=way, paths=paths):
                self.pages.asked.clear()
                done, copy = self.fetch(way, paths)
                self.assertEqual(self.inside(), [])
                self.assertNotEqual(done.returncode, 0)
                self.assertFalse((copy / "docs/page").exists())
                fetched = (copy / ".git/FETCH_HEAD").read_text()
                self.assertEqual(bool(fetched), way == "later2/")


class CheckOptionTests(SourceCase):
    def main(self, *args):
        out = io.StringIO()
        with redirect_stdout(out):
            code = docs_sources.main(["--repo", str(self.repo), *args])
        return code, json.loads(out.getvalue())

    def test_only_check_contacts_the_sources(self):
        self.resolve(
            {"type": "git", "location": GITHUB},
            {"type": "url", "location": "https://docs.example.com/"},
            {"type": "url", "location": "the wiki"},
            {"type": "path", "location": "."},
        )
        answer = subprocess.CompletedProcess([], 128, "", "fatal: no such thing")
        page = ("application/pdf", "https://docs.example.com/", b"%PDF-")
        with (
            mock.patch.object(docs_sources, "_run_git", return_value=answer) as git,
            mock.patch.object(docs_sources, "_get", return_value=page) as get,
        ):
            code, offline = self.main()
            self.assertEqual((code, git.call_count, get.call_count), (0, 0, 0))
            code, checked = self.main("--check")
        # A source that cannot be read does not make the configuration invalid.
        self.assertEqual((code, checked["ok"]), (0, True))
        get.assert_called_once_with("https://docs.example.com/")
        first, second, *others = checked["sources"]
        self.assertIn("no access: no such thing", first["problem"])
        self.assertEqual(second["content_type"], "application/pdf")
        self.assertEqual(others, offline["sources"][2:])

    def test_check_with_an_invalid_or_missing_configuration(self):
        self.assertEqual(self.main("--check")[1]["scope"], "none")
        self.resolve({"type": "ftp", "location": "x"})
        self.assertEqual(self.main("--check")[0], 1)


class KeptCopyTests(unittest.TestCase):
    """The command that the resolver prints for a Git source."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="with space ")
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.source = self.base / "source"
        self.source.mkdir()
        self.project = self.base / "project"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env |= {
            "HOME": str(self.base),
            "XDG_CACHE_HOME": "",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        self.git("init", "-q", "-b", "main")
        self.save("one", "first")

    def git(self, *args):
        who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
        return subprocess.run(
            ["git", *who, *args],
            cwd=self.source,
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def save(self, name, text):
        (self.source / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", name)

    def fetched(self, folder, *value):
        """Return the time that the copy notes for its last good fetch, or set it."""
        note = ["git", "config", "--file", folder / ".git/config", "copy.fetched"]
        return subprocess.run(
            [*note, *value], check=True, capture_output=True, text=True
        ).stdout.strip()

    def read(self, *lines, **fields):
        """Run the command and return the commit, the folder and expected other lines."""
        source = {"type": "git", "location": f"file://{self.source}", **fields}
        # In the user's own file: a project's file names no folder outside of it.
        config = self.base / docs_sources.CONFIG
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps(source))
        self.project.mkdir(exist_ok=True)
        script = Path(docs_sources.__file__)
        found = subprocess.run(
            [sys.executable, "-B", script, "--repo", self.project],
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        source = json.loads(found)["sources"][0]
        # A model may copy the command from the JSON text as it stands there.
        self.assertIn(source["fetch_command"], found)
        out = subprocess.run(
            ["sh", "-c", source["fetch_command"]],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        commit, *others = out.stdout.splitlines()
        self.assertEqual(others, list(lines))
        return commit, Path(source["copy"])

    def test_a_later_task_updates_the_same_copy(self):
        commit, folder = self.read()
        self.assertEqual(commit, self.git("rev-parse", "HEAD"))
        self.assertEqual(folder.parent, self.base / ".cache/prime-agent-docs")
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        # The cleaner reads this note, see cleanup.py.
        note = ["git", "config", "--file", folder / ".git/config", "--get-regexp"]
        noted = subprocess.run(
            [*note, r"^project\."], check=True, capture_output=True, text=True
        ).stdout
        project = re.escape(str(self.project))
        self.assertRegex(noted, rf"^project\.{project}\.read \d+\n$")
        self.save("two", "second")
        self.git("rm", "-q", "one")
        self.save("three", "third")
        (folder / "one").write_text("changed by accident")
        again, same = self.read()
        self.assertEqual((again, same), (self.git("rev-parse", "HEAD"), folder))
        names = {p.name for p in folder.iterdir()} - {".git"}
        self.assertEqual(names, {"two", "three"})

    def test_only_a_good_fetch_notes_its_time(self):
        start = int(time.time())
        _, folder = self.read()
        self.assertLessEqual(start, int(self.fetched(folder)))
        self.assertLessEqual(int(self.fetched(folder)), time.time())
        self.fetched(folder, "1000")
        away = self.source.rename(self.base / "away")
        with self.assertRaisesRegex(AssertionError, "!= 0"):  # the command fails
            self.read()
        self.assertEqual(self.fetched(folder), "1000")
        away.rename(self.source)
        self.read()
        self.assertLessEqual(start, int(self.fetched(folder)))

    def test_only_the_chosen_folders_are_there_and_a_missing_one_is_named(self):
        for folder in ("docs", "docs/a b", "src"):
            (self.source / folder).mkdir()
            self.save(f"{folder}/page", "text")
        whole = self.read()[1]
        self.assertTrue((whole / "src/page").exists())
        paths = ["docs/a b/", "usr/", "one"]
        _, folder = self.read("MISSING in the repository: usr", paths=paths)
        # Different folders of one repository do not replace each other.
        self.assertNotEqual(folder, whole)
        self.assertTrue((folder / "docs/a b/page").exists())
        self.assertTrue((folder / "one").exists())
        self.assertFalse((folder / "docs/page").exists())
        self.assertFalse((folder / "src").exists())
        self.assertEqual(self.read(paths=["."])[1], whole)
        self.assertTrue((whole / "src/page").exists())

    def test_apostrophes_do_not_end_the_quotes(self):
        self.project = self.base / "Bob's app"
        (self.source / "Bob's docs").mkdir()
        self.save("Bob's docs/page", "text")
        # The value must stay text, also when copied from the JSON.
        hostile = f"x'; touch {self.base}/PWNED; '"
        _, folder = self.read(
            f"MISSING in the repository: {hostile}", paths=["Bob's docs", hostile]
        )
        self.assertTrue((folder / "Bob's docs/page").exists())
        self.assertFalse((self.base / "PWNED").exists())
        self.assertIn(str(self.project), (folder / ".git/config").read_text())

    def test_every_letter_survives_a_copy_from_the_json(self):
        odd = 'Bücher "neu" \\n Bob\'s $b 本 😀'
        self.project = self.base / odd
        (self.source / odd.replace("\\", "")).mkdir()
        name = odd.replace("\\", "")
        self.save(f"{name}/page", "text")
        _, folder = self.read(paths=[name])
        self.assertTrue((folder / name / "page").exists())
        key = ["git", "config", "--file", folder / ".git/config", "--name-only"]
        found = subprocess.run(
            [*key, "--get-regexp", "^project"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        self.assertEqual(found, f"project.{self.project}.read\n")
        # What nobody sees, or the output cannot show, stays escaped.
        with mock.patch.object(
            sys, "stdout", io.TextIOWrapper(io.BytesIO(), "latin-1")
        ):
            text = docs_sources._json({"a": "ü 本 😀 \u202e \udcff"})
        self.assertIn(r"ü \u672c \ud83d\ude00 \u202e \udcff", text)
        self.assertEqual(json.loads(text), {"a": "ü 本 😀 \u202e \udcff"})

    def test_a_path_with_a_backslash_in_a_shell_that_reads_it_in_echo(self):
        """As dash does it, which is `sh` on Ubuntu."""
        self.save("name", "text")
        source = {"type": "git", "location": f"file://{self.source}"}
        source["paths"] = ["\\name"]  # what Git reads as: exactly this name
        docs_sources.add_fetch_command(source, self.project, self.base)
        out = subprocess.run(
            ["bash", "-O", "xpg_echo", "-c", source["fetch_command"]],
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertNotIn("MISSING", out.stdout)
        self.assertTrue(Path(source["copy"], "name").exists())

    def test_git_lfs_asks_no_server_that_a_repository_names(self):
        # As `git lfs install` sets it: what this prints would come from the server.
        (self.base / ".gitconfig").write_text(
            '[filter "lfs"]\n\tclean = cat\n\trequired = true\n'
            '\tsmudge = "test 0$GIT_LFS_SKIP_SMUDGE = 01 && cat || echo asked"\n'
        )
        self.save(".gitattributes", "*.pdf filter=lfs\n")
        pointer = "version https://git-lfs.github.com/spec/v1\n"
        self.save("rules.pdf", pointer)
        for fields in ({}, {"paths": ["rules.pdf"]}):
            _, folder = self.read(**fields)
            self.assertEqual((folder / "rules.pdf").read_text(), pointer)

    def test_a_copy_of_an_older_version_still_works(self):
        self.save("two", "second")
        _, folder = self.read()
        shutil.rmtree(folder)
        subprocess.run(["git", "init", "-q", folder], env=self.env, check=True)
        for args in (("sparse-checkout", "set", "--no-cone", "/one"), ("status",)):
            subprocess.run(
                ["git", "-C", folder, *args],
                env=self.env,
                check=True,
                capture_output=True,
            )
        self.read()
        self.assertTrue((folder / "two").exists())

    def test_the_command_asks_nobody_and_works_beside_another_repository(self):
        show = f"({docs_sources.GIT_NEVER_ASKS}; env)"
        for ssh, expected in (
            ("ssh -v", "ssh -v -oBatchMode=yes"),
            ("/opt/PuTTY/PLINK -batch", "/opt/PuTTY/PLINK -batch"),
        ):
            with self.subTest(ssh=ssh):
                env = {**self.env, "GIT_SSH_COMMAND": ssh, "GIT_DIR": "/nowhere"}
                found = subprocess.run(
                    ["sh", "-c", show], env=env, capture_output=True, text=True
                ).stdout.splitlines()
                self.assertIn(f"GIT_SSH_COMMAND={expected}", found)
                self.assertIn("GIT_ALLOW_PROTOCOL=https:http:ssh:file", found)
                self.assertFalse([line for line in found if "GIT_DIR=" in line])
        self.env["GIT_DIR"] = str(self.source / ".git")  # as in a hook of that one
        commit, folder = self.read()
        self.assertEqual(commit, self.git("rev-parse", "HEAD"))
        self.assertEqual((folder / "one").read_text(), "first")

    def test_each_ref_has_its_own_copy(self):
        self.git("branch", "old")
        self.save("two", "second")
        _, new = self.read()
        _, old = self.read(ref="old")
        self.assertNotEqual(new, old)
        self.assertEqual((new / "two").read_text(), "second")
        self.assertFalse((old / "two").exists())
        # The name that versions before v0.5.7 computed in the shell.
        text = f"file://{self.source}\nold\n"
        name = subprocess.run(
            ["git", "hash-object", "--stdin"],
            input=text,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(old.name, name)


if __name__ == "__main__":
    unittest.main()
