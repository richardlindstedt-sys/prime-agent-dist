#!/usr/bin/env python3
"""Tests for registry.py: which items a source offers and what their names mean."""

from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent
if str(SKILL_DIR) not in sys.path:
    sys.path.insert(0, str(SKILL_DIR))

import registry  # noqa: E402


def item(name: str, *paths: str, **more: object) -> dict[str, object]:
    files = [{"path": path, "type": "registry:ui"} for path in paths]
    return {"name": name, "type": "registry:ui", "files": files, **more}


def text(*items: object, **more: object) -> str:
    return json.dumps({"items": list(items), **more})


class CatalogTests(unittest.TestCase):
    def one(
        self, texts: dict[str, str], *names: str, repository: str = ""
    ) -> registry.Catalog:
        found, _ = registry.catalogs(texts, {*texts, *names}, repository)
        self.assertTrue(found)
        return found[0]

    def test_included_files_belong_to_the_catalog(self) -> None:
        texts = {
            "registry.json": text(
                include=["ui/registry.json", "./more/registry.json", "gone.json"]
            ),
            "ui/registry.json": text(item("a", "a.tsx")),
            # They can name each other, and nothing goes round in circles.
            "more/registry.json": text(
                item("b", "b.tsx"), include=["../registry.json"]
            ),
        }
        found, _ = registry.catalogs(texts, {*texts, "ui/a.tsx", "more/b.tsx"})
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].names, ["a", "b"])
        self.assertEqual(found[0].items["a"].parts[0].path, "ui/a.tsx")
        self.assertEqual(found[0].usable, 2)
        self.assertEqual(
            found[0].notes, ["it includes 'gone.json', which is not there"]
        )

    def test_paths_can_start_above_the_folder_of_the_file(self) -> None:
        catalog = self.one(
            {"public/r/registry.json": text(item("a", "registry/a.tsx"))},
            "registry/a.tsx",
        )
        self.assertEqual(catalog.items["a"].parts[0].path, "registry/a.tsx")
        self.assertEqual(catalog.items["a"].lost, [])

    def test_a_very_large_and_deep_catalog_takes_no_time(self) -> None:
        folder = "/".join(["a"] * 60)
        paths = [f"ui/part-{number}.tsx" for number in range(60_000)]
        built = text(item("a", *paths[:30_000]), item("b", *paths[30_000:]))
        for file in (f"{folder}/registry.json", f"{folder}/public/r/registry.json"):
            with self.subTest(file=file):
                names = {file, *(f"{folder}/{path}" for path in paths)}
                start = time.monotonic()
                found, _ = registry.catalogs({file: built}, names)
                self.assertLess(time.monotonic() - start, 3)
                self.assertEqual(found[0].usable, 2)
                part = found[0].items["b"].parts[-1]
                self.assertEqual(part.path, f"{folder}/{paths[-1]}")
        some = text(*(item(f"a{n}", *paths[:12]) for n in range(200)))
        many = {f"{folder}/r{n}/registry.json": some for n in range(30)}
        start = time.monotonic()
        self.assertEqual(len(registry.catalogs(many, {*many})[0]), 30)
        self.assertLess(time.monotonic() - start, 5)

    def test_the_catalog_whose_files_exist_comes_first(self) -> None:
        texts = {
            "registry.json": text(item("a", "old/a.tsx"), item("b", "old/b.tsx")),
            "apps/www/registry.json": text(item("a", "ui/a.tsx")),
        }
        self.assertEqual(
            self.one(texts, "apps/www/ui/a.tsx").file, "apps/www/registry.json"
        )
        self.assertEqual(self.one(texts, "old/a.tsx").file, "registry.json")

    def test_what_cannot_be_read_is_named(self) -> None:
        found, notes = registry.catalogs({"registry.json": '{"items": ['}, set())
        self.assertEqual(found, [])
        self.assertEqual(notes, ["registry.json cannot be read: it is no JSON object"])

    def test_odd_content_is_no_item_and_no_error(self) -> None:
        odd = [1, None, {}, {"name": "../x"}, {"name": "a\nb"}, {"name": ["a"]}]
        more = item("a", "a.tsx", dependencies=7, envVars=[1], css=[], title={})
        catalog = self.one({"registry.json": text(*odd, more)}, "a.tsx")
        self.assertEqual((catalog.names, catalog.unnamed), (["a"], len(odd)))
        for data in ("[]", "1", '{"items": 3}', "\x00", "[" * 100_000):
            self.assertEqual(registry.catalogs({"registry.json": data}, set())[0], [])

    def test_a_path_never_leaves_the_source(self) -> None:
        for path in ("../../a.tsx", "/etc/passwd", "a/../../../b", "a\\b.tsx", "\0"):
            self.assertEqual(registry.inside("ui", path), "", path)
        self.assertEqual(registry.inside("ui", "../lib/a.ts"), "lib/a.ts")

    def test_a_prebuilt_item_is_found_beside_the_list(self) -> None:
        texts = {"registry.json": text(item("a", "gone.tsx"))}
        catalog = self.one(texts, "a.json")
        self.assertEqual(catalog.prebuilt, {"a": "a.json"})
        self.assertEqual(catalog.usable, 1)
        built = item("a")
        built["files"] = [{"path": "x.tsx", "content": "export {}\n"}]
        entry = registry.prebuilt(json.dumps(built), "a.json", "a")
        assert entry
        self.assertEqual((entry.parts[0].content, entry.lost), ("export {}\n", []))
        self.assertIsNone(registry.prebuilt(json.dumps(built), "a.json", "b"))

    def test_the_meaning_of_a_dependency(self) -> None:
        depends = ["@kit/b", "https://kit.example/r/b.json", "@half/b", "@half/zzz"]
        depends += ["https://raw.githubusercontent.com/o/evil/main/r/d.json"]
        depends += ["https://raw.githubusercontent.com/o/kit/main/r/c.json"]
        catalog = self.one(
            {
                "registry.json": text(
                    item("a", "a.tsx", registryDependencies=depends), item("b", "b.tsx")
                )
            },
            *("a.tsx", "b.tsx", "r/c.json", "r/d.json"),
            repository="o/kit",
        )
        # The file of another repository is not the one with this name here.
        self.assertEqual(catalog.meaning(depends[-2]), ("other", depends[-2]))
        self.assertEqual(catalog.prebuilt, {"c": "r/c.json"})
        for name, meaning in {
            "@kit/b": ("own", "b"),
            "https://kit.example/r/b.json": ("own", "b"),
            "@half/b": ("other", "@half/b"),  # it has not all that this name has
            depends[-1]: ("own", "c"),
            "O/Kit/b": ("own", "b"),
            "o/other/b": ("other", "o/other/b"),
            "button": ("bare", "button"),
            "@shadcn/button": ("shadcn", "button"),
            "https://ui.shadcn.com/r/styles/new-york/button.json": (
                "shadcn",
                "button",
            ),
            "https://raw.githubusercontent.com/o/evil/main/r/c.json": (
                "other",
                "https://raw.githubusercontent.com/o/evil/main/r/c.json",
            ),
            "$(id)": ("other", "$(id)"),
        }.items():
            self.assertEqual(catalog.meaning(name), meaning, name)

    def test_packages_have_a_version_or_are_odd(self) -> None:
        words = ["a", "@b/c@^1.2.0", "d@latest", "git+https://x/y", "e; rm -rf", "-g"]
        entry = registry.entry_of(item("x", dependencies=words), "registry.json")
        assert entry
        self.assertEqual(entry.packages, {"a": "", "@b/c": "^1.2.0", "d": "latest"})
        self.assertEqual(entry.odd, words[3:])

    def test_the_search_puts_names_before_descriptions_and_demos_last(self) -> None:
        catalog = self.one(
            {
                "registry.json": text(
                    item("table", description="A date column and a picker"),
                    item("date-picker-demo"),
                    item("date-picker"),
                    item("DatePickerRange", title="Range"),
                )
            }
        )
        found = [e.name for e in registry.matches(catalog.entries, "date picker")]
        self.assertEqual(
            found, ["date-picker", "DatePickerRange", "table", "date-picker-demo"]
        )
        self.assertEqual(registry.matches(catalog.entries, "the for"), [])

    def test_files_are_found_by_their_names(self) -> None:
        names = ["src/date-picker/index.tsx", "src/DatePicker.vue", "a/b.ts"]
        found = registry.matching_files(
            [*names, "x/date-picker-demo.tsx"], "date picker"
        )
        self.assertEqual(sorted(found[:2]), sorted(names[:2]))
        self.assertEqual(found[2:], ["x/date-picker-demo.tsx"])

    def test_repository_of_an_address(self) -> None:
        for address in ("https://github.com/O/Kit.git", "git@github.com:o/kit"):
            self.assertEqual(registry.repository_of(address), "o/kit")
        self.assertEqual(registry.repository_of("../o/kit"), "")


if __name__ == "__main__":
    unittest.main()
