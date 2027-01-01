#!/usr/bin/env python3
"""Tests for docs_search.py. The websites are small servers on this computer."""

from __future__ import annotations

import gzip
import io
import json
import re
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from asyncio import run
from contextlib import redirect_stdout
from datetime import date
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SKILL_DIR))

import docs_search  # noqa: E402
import docs_sources  # noqa: E402

FILL = "This sentence makes the page long enough to count as a page with text. " * 4


def page(
    title: str, body: str = FILL, links: tuple[str, ...] = (), head: str = ""
) -> str:
    menu = "".join(f'<a href="{link}">menu entry</a>' for link in links)
    return (
        f"<!doctype html><html><head><title>{title} | Site</title>{head}</head><body>"
        f"<nav>{menu}</nav><main><h1>{title}</h1><p>{body}</p></main>"
        "<footer>imprint</footer></body></html>"
    )


class Case(unittest.TestCase):
    """A project, a home folder, and a website that is a dictionary."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="with space ")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.repo, self.home = self.tmp / "repo", self.tmp / "home"
        (self.repo / ".git").mkdir(parents=True)
        self.home.mkdir()
        env = {
            k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "XDG_"))
        }
        self.useFixture(
            mock.patch.dict(os.environ, {**env, "HOME": str(self.home)}, clear=True)
        )
        self.useFixture(mock.patch.object(docs_search, "PAUSE", 0))
        self.addCleanup(os.umask, os.umask(0o022))
        self.site: dict[str, object] = {}
        self.asked: list[str] = []
        self.sent: list[dict[str, str]] = []

    def useFixture(self, patch) -> None:
        patch.start()
        self.addCleanup(patch.stop)

    def serve(self) -> str:
        """Start a website from self.site: path -> text, bytes, status or a reply."""
        case = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                case.asked.append(self.path)
                case.sent.append(dict(self.headers))
                found = case.site.get(self.path, 404)
                found = found() if callable(found) else found
                if isinstance(found, list):  # one answer after the other
                    found = found.pop(0) if len(found) > 1 else found[0]
                status, headers = 200, {"Content-Type": "text/html; charset=utf-8"}
                if isinstance(found, int):
                    status, found = found, b""
                elif isinstance(found, tuple):
                    status, more, found = found
                    headers.update(more)
                body = found.encode() if isinstance(found, str) else found
                self.send_response(status)
                for name, value in {"Content-Length": len(body), **headers}.items():
                    self.send_header(name, str(value))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        return f"http://127.0.0.1:{server.server_port}"

    def configure(self, *sources: dict[str, object], project: bool = False) -> None:
        """Write the user's own file, or that of the project, which may not name a site
        on this computer."""
        config = (self.repo if project else self.home) / docs_sources.CONFIG
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(json.dumps({"sources": sources}))

    def source(self, number: int = 0) -> dict[str, str]:
        source = docs_sources.resolve_sources(self.repo, self.home)["sources"][number]
        docs_sources.add_fetch_command(source, self.repo, self.home)
        return source

    def run_main(self, *args: str, code: int = 0) -> str:
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(docs_search.main(["--repo", str(self.repo), *args]), code)
        return out.getvalue()

    def copy(self, *args: str, code: int = 0) -> str:
        return self.run_main("--copy", self.source()["copy"], *args, code=code)

    def files(self) -> dict[str, str]:
        folder = Path(self.source()["copy"])
        return {
            path.relative_to(folder).as_posix(): path.read_text(errors="replace")
            for path in folder.rglob("*")
            if path.is_file() and ".git" not in path.relative_to(folder).parts
        }


class PageTests(unittest.TestCase):
    def text(self, body: str) -> str:
        return docs_search.Page(body).text

    def test_a_web_page_becomes_simple_markdown(self) -> None:
        found = docs_search.Page(
            "<title>Limits | Site</title><nav>menu</nav><div role=main><h1>Limits"
            '<a class=headerlink href="#limits">\xb6</a></h1><p>Use <code>max_rate</code>'
            " &amp;\n more.<h2>Table</h2><table><tr><th>Name<th>Value</tr><tr><td>a"
            "<td>1</tr></table><ul><li>one<li>two</ul><pre><span>if x:</span>\n    y()"
            f"</pre><div><p>{FILL}</div></div><div>after the main part</div>"
            "<script>var no</script><footer>imprint</footer>"
        )
        self.assertEqual(found.title, "Limits")
        self.assertTrue(
            found.text.startswith(
                "# Limits\n\nUse `max_rate` & more.\n\n## Table\n\n | Name | Value\n"
                " | a | 1\n\n- one\n- two\n```\nif x:\n    y()\n```\n"
            ),
            found.text,
        )
        for word in ("menu", "after", "var no", "imprint"):
            self.assertNotIn(word, found.text)

    def test_the_header_and_the_notes_of_an_article_belong_to_it(self) -> None:
        text = self.text(
            "<header>logo</header><aside>sidebar</aside><main><article><header><h1>Title"
            f"</h1></header><aside>Note: careful</aside><p>{FILL}</article></main>"
        )
        self.assertTrue(text.startswith("# Title"), text)
        self.assertIn("Note: careful", text)
        self.assertNotIn("logo", text)
        self.assertNotIn("sidebar", text)

    def test_a_list_of_articles_is_not_cut_to_the_first(self) -> None:
        text = self.text(f"<article>one {FILL}</article><article>two {FILL}</article>")
        self.assertIn("one", text)
        self.assertIn("two", text)


class SectionTests(unittest.TestCase):
    def headings(self, text: str, kind: str = "markdown") -> list[tuple[str, str]]:
        return [part[:2] for part in docs_search.sections(text, kind)[1]]

    def test_markdown(self) -> None:
        text = "---\ntitle: 'Guide'\n---\nintro\n\n# One #\n```\n# no heading\n```\n## Two\nx\n"
        self.assertEqual(docs_search.sections(text, "markdown")[0], "Guide")
        self.assertEqual(
            self.headings(text), [("", ":4"), ("One", ":6"), ("Two", ":10")]
        )
        self.assertEqual(
            self.headings("# C#\nx\n## a = b ##"), [("C#", ":1"), ("a = b", ":3")]
        )
        # A line between two paragraphs is not the start of values or of code.
        self.assertEqual(
            self.headings("a\n\n---\n\n# One\nx"), [("", ":1"), ("One", ":5")]
        )
        # The copy of a site can link each heading to itself.
        self.assertEqual(
            self.headings("# [Locking](#locking) ![x](a.png)\nx"),
            [("Locking x", ":1")],
        )

    def test_restructured_text_and_asciidoc(self) -> None:
        text = "=====\nTitle\n=====\n\ntext\n\nPart one\n--------\nmore\n"
        title, parts = docs_search.sections(text, "rst")
        self.assertEqual(title, "Title")
        self.assertEqual(
            [part.heading for part in parts if part.heading], ["Title", "Part one"]
        )
        self.assertIn("more", parts[-1].text)
        text = "= Title\n\n== Part\n----\n== no heading\n----\nx\n"
        self.assertEqual(
            self.headings(text, "asciidoc"), [("Title", ":1"), ("Part", ":3")]
        )


class NameTests(unittest.TestCase):
    def test_a_page_has_one_key_however_it_is_linked(self) -> None:
        for url in ("/a/b", "/a/b/", "/a/b.html", "/a/b.html.md", "/a//b/index.html#c"):
            with self.subTest(url=url):
                url = docs_search.page_address(
                    f"https://x.example{url}?utm=1".replace("#c?", "?")
                )
                self.assertEqual(docs_search.page_key(url), "/a/b")
        first, second = (
            docs_search.page_key(
                docs_search.page_address(f"https://x.example/show?id={n}#top")
            )
            for n in (1, 2)
        )
        self.assertNotEqual(first, second)

    def test_the_parameter_that_names_a_page_is_kept_without_the_others(self) -> None:
        for query, kept in (
            ("pageId=7", "pageId=7"),
            ("lang=en&id=7&type=5", "id=7"),
            ("sysparm_article=KB1&utm_source=x", "sysparm_article=KB1"),
            ("doc=install&chapter=2", "doc=install&chapter=2"),
            ("page=install", "page=install"),
            ("page=2", ""),  # the next part of a list
            ("page=%2Fdocs%2Finstall", ""),  # a form for comments about that page
            ("page=/docs/install", ""),
            ("session_id=7", ""),
            ("view=latest&tab=linux", ""),
            ("id=", ""),
        ):
            with self.subTest(query=query):
                url = docs_search.page_address(f"https://x.example/show?{query}")
                self.assertEqual(url.partition("?")[2], kept)

    def test_a_markdown_version_is_cited_with_the_address_of_its_page(self) -> None:
        for url, expected in (
            ("https://x.example/guide/index.md", "https://x.example/guide/"),
            ("https://x.example/guide/index.html.md", "https://x.example/guide/"),
            ("https://x.example/a.html.md", "https://x.example/a.html"),
            ("https://x.example/a.md", "https://x.example/a.md"),
            ("https://x.example/a", "https://x.example/a"),
        ):
            with self.subTest(url=url):
                self.assertEqual(docs_search.web_address(url), expected)

    def test_no_name_leaves_the_folder_or_is_hidden(self) -> None:
        for key in (
            "/.git/config",
            "/../../x",
            "/%2e%2e/%2e%2e/x",
            "/a/%2Fetc/x",
            "/..",
            "",
        ):
            with self.subTest(key=key):
                parts = docs_search.file_name(key, ".md").split("/")
                self.assertFalse(
                    [part for part in parts if part.startswith(".") or not part]
                )
        self.assertLess(
            len(docs_search.file_name("/" + "ä" * 400, ".md").encode()), 100
        )


class CopyTests(Case):
    def test_the_list_of_the_site_gives_the_pages(self) -> None:
        names = [f"/docs/p{n}" for n in range(12)]
        base = self.serve()
        links = "\n".join(f"- [P]({base}{name}.md): x" for name in names)
        links += f"\n- [Other](https://elsewhere.example/docs/x.md)\n- [Blog]({base}/blog.md)"
        plain = {"Content-Type": "text/markdown"}
        self.site = {
            "/docs/": page("Start"),
            "/docs/llms.txt": (200, {"Content-Type": "text/plain"}, f"# Site\n{links}"),
            **{
                f"{n}.md": (200, plain, f"# Page {n}\n\nabout {n}. {FILL}")
                for n in names
            },
        }
        self.configure({"type": "url", "location": f"{base}/docs/", "name": "Site"})
        out = self.copy()
        self.assertIn(
            "Site: complete, 13 pages, found through llms.txt and the links", out
        )
        files = self.files()
        self.assertEqual(len(files), 13)
        self.assertTrue(
            files["docs/p3.md"].startswith(
                f"---\ntitle: Page /docs/p3\nurl: {base}/docs/p3.md\n---\n\n# Page /docs/p3\n"
            )
        )
        self.assertNotIn("/blog.md", self.asked)
        self.assertFalse(Path(self.source()["copy"]).stat().st_mode & 0o077)
        # The commit is what a reviewer reads, and nothing is asked again soon.
        folder = self.source()["copy"]
        revision = docs_search.revision_of(Path(folder))
        self.assertIn(f"Commit: {revision}", out)
        self.asked.clear()
        self.assertIn(revision, self.copy())
        self.assertEqual(self.asked, [])

    def test_a_sitemap_gives_the_pages_without_other_versions(self) -> None:
        base = self.serve()
        names = [f"/docs/{part}p{n}" for n in range(11) for part in ("", "1.2/", "de/")]
        names += ["/docs/v9/only-there", "/docs/app/go/p1"]
        inner = "".join(f"<url><loc>{base}{name}</loc></url>" for name in names)
        self.site = {
            "/docs": page("Start"),
            "/robots.txt": (
                200,
                {"Content-Type": "text/plain"},
                f"Sitemap: {base}/all.xml",
            ),
            "/all.xml": f"<sitemapindex><loc>{base}/docs.xml.gz</loc></sitemapindex>",
            "/docs.xml.gz": gzip.compress(f"<urlset>{inner}</urlset>".encode()),
            **{name: page(name) for name in names},
        }
        self.configure({"type": "url", "location": f"{base}/docs"})
        out = self.copy()
        self.assertIn("complete, 14 pages, found through its sitemap", out)
        self.assertIn("Left out: 22 pages in other versions or languages", out)
        self.assertIn("docs/v9/only-there.md", self.files())

    def test_links_are_followed_when_there_is_no_list(self) -> None:
        base = self.serve()
        self.site = {
            "/": (302, {"Location": "/en/latest/"}, b""),
            "/en/latest/": page(
                "Start", links=("a.html", "/en/old/x", "b/", "pic.png")
            ),
            "/en/latest/a.html": page(
                "A", links=("b/index.html#part", "gone", "https://x.example/")
            ),
            "/en/latest/b/": page(
                "B",
                links=("../a.html", "javascript:void(0)", "moved", "/en/latest/out"),
            ),
            "/en/latest/out": (301, {"Location": "/elsewhere"}, b""),
            "/elsewhere": page("Elsewhere"),
            "/en/latest/b/index.html": page("B"),
            "/en/latest/b/moved": (301, {"Location": "/en/latest/c?utm=2"}, b""),
            "/en/latest/c?utm=2": page("C"),
            "/en/latest/c": page("C"),
        }
        self.configure({"type": "url", "location": base})
        self.assertIn("complete, 4 pages, found through the links", self.copy())
        expected = [
            "en/latest.md",
            "en/latest/a.md",
            "en/latest/b.md",
            "en/latest/c.md",
        ]
        self.assertEqual(sorted(self.files()), expected)
        self.assertNotIn("/en/old/x", self.asked)

    def test_markdown_versions_are_preferred(self) -> None:
        base = self.serve()
        names = [f"/d/p{n}" for n in range(11)]
        link = '<link rel="alternate" type="text/markdown" href="{}.md">'
        self.site = {
            "/d/": page("Start", head=link.format("/d")),
            "/sitemap.xml": "".join(f"<loc>{base}{name}</loc>" for name in names),
            **{name: page(name, "from the web page " + FILL) for name in names},
            **{
                f"{n}.md": (
                    200,
                    {"Content-Type": "text/markdown"},
                    f"# {n}\n\nshort {FILL}",
                )
                for n in names[1:]
            },
            "/d/p0.md": page("Not found, but with status 200"),
        }
        self.configure({"type": "url", "location": f"{base}/d/"})
        self.copy()
        files = self.files()
        self.assertIn("from the web page", files["d/p0.md"])
        self.assertIn("short", files["d/p5.md"])
        self.assertNotIn("/d/p5", self.asked)

    def test_only_the_configured_folders_are_copied(self) -> None:
        base = self.serve()
        names = [
            f"/docs/{part}/p{n}" for part in ("api", "guide", "news") for n in range(6)
        ]
        self.site = {
            "/docs/": page("Start"),
            "/sitemap.xml": "".join(f"<loc>{base}{name}</loc>" for name in names),
            **{name: page(name) for name in names},
        }
        self.configure(
            {"type": "url", "location": f"{base}/docs/", "paths": ["api/", "guide"]}
        )
        self.assertIn("complete, 12 pages", self.copy())

    def test_pages_that_differ_only_in_the_query_are_all_copied(self) -> None:
        base = self.serve()
        links = ("view?doc=a", "view?doc=b", "view?doc=b&lang=de", "view?colour=red")
        names = [f"/d/view?kb={n}" for n in range(12)]
        more = [f"{name}&lang={code}" for name in names for code in ("de", "en")]
        self.site = {
            "/d/": page("Start", links=links),
            **{f"/d/{link}": page(link) for link in links},
            **{name: page(name, f"walrus{name[-1]} {FILL}") for name in names},
            "/d/view": page("View"),
        }
        self.configure({"type": "url", "location": f"{base}/d/"})
        self.assertIn("complete, 4 pages, found through the links", self.copy())
        # The list of the site shows which other parameter chooses a page here: 12 more.
        self.site["/sitemap.xml"] = self.sitemap(base, more).replace("&", "&amp;")
        self.assertIn("complete, 16 pages, found through its", self.copy("--renew"))
        self.assertIn(f"\n   {base}/d/view?kb=7\n", self.run_main("walrus7"))

    def test_an_address_with_a_parameter_still_stands_for_its_folder(self) -> None:
        base = self.serve()
        self.site = {
            "/d?page=intro": page("Intro", links=("/d/a", "/d?page=more", "/x")),
            "/d?page=more": page("More"),
            "/d/a": page("A"),
        }
        self.configure({"type": "url", "location": f"{base}/d?page=intro"})
        self.assertIn("complete, 3 pages", self.copy())
        self.assertNotIn("/x", self.asked)

    def test_a_long_copy_goes_on_later_and_says_that_it_is_not_complete(self) -> None:
        base = self.serve()
        names = [f"/d/p{n}" for n in range(12)]
        self.site = {
            "/d/": page("Start"),
            "/sitemap.xml": "".join(f"<loc>{base}{name}</loc>" for name in names),
            **{name: page(name, f"walrus {FILL}") for name in names},
        }
        self.configure({"type": "url", "location": f"{base}/d/", "name": "Site"})
        clock = iter(range(100_000))
        with mock.patch.object(docs_search.time, "monotonic", lambda: next(clock)):
            out = self.copy("--seconds", "60")
        self.assertIn("are still missing. Run the same command again", out)
        self.assertRegex(
            self.run_main("walrus"), r"NOT COMPLETE, \d+ pages are missing"
        )
        self.assertIn("Site: complete, 13 pages", self.copy())
        self.assertEqual(self.asked.count("/d/p1"), 1)
        self.assertNotIn("NOT COMPLETE", self.run_main("walrus"))

    def test_too_many_pages_are_named_and_not_hidden(self) -> None:
        base = self.serve()
        names = [f"/d/deep/er/p{n}" for n in range(12)] + ["/d/overview"]
        self.site = {
            "/d/": page("Start"),
            "/sitemap.xml": "".join(f"<loc>{base}{name}</loc>" for name in names),
            **{name: page(name, f"walrus {FILL}") for name in names},
        }
        self.configure({"type": "url", "location": f"{base}/d/"})
        out = self.copy("--pages", "5")
        self.assertIn("NOT COMPLETE, 5 pages", out)
        self.assertIn("The site has 14 or more pages below this address", out)
        self.assertIn("d/overview.md", self.files())
        self.assertIn("NOT COMPLETE, 9 pages are missing", self.run_main("walrus"))
        self.site["/d/"] = 503  # a reading that cannot begin changes nothing
        self.assertIn("Stopped: HTTP 503", self.copy("--renew"))
        self.assertIn("NOT COMPLETE, 9 pages are missing", self.run_main("walrus"))

    def test_a_new_reading_brings_changes_and_removes_what_is_gone(self) -> None:
        base = self.serve()
        self.site = {
            "/d/": page("Start", links=("a", "b")),
            "/d/a": page("A", f"old {FILL}"),
            "/d/b": page("B"),
        }
        self.configure({"type": "url", "location": f"{base}/d/"})
        self.copy()
        before = docs_search.revision_of(Path(self.source()["copy"]))
        # A page that fails stays, and does not keep the one that is gone.
        self.site.update({"/d/": page("Start", links=("a",)), "/d/a": 500, "/d/b": 404})
        self.assertIn("Could not be read: 1 pages", self.copy("--renew"))
        self.assertEqual(sorted(self.files()), ["d.md", "d/a.md"])
        self.site["/d/a"] = page("A", f"new {FILL}")
        self.copy()
        self.assertIn("new", self.files()["d/a.md"])
        folder = Path(self.source()["copy"])
        self.assertIn("old", docs_search._git(folder, "show", f"{before}:d/a.md"))
        # Without the site, the copy stays as it is.
        self.site.clear()
        out = self.copy("--renew")
        self.assertIn("Stopped: HTTP 404", out)
        self.assertEqual(sorted(self.files()), ["d.md", "d/a.md"])

    def test_sites_that_cannot_be_copied_are_named_with_the_reason(self) -> None:
        base = self.serve()
        plain = {"Content-Type": "text/plain"}
        self.site = {
            "/empty/": "<html><body><div id=root></div><script>x</script></body></html>",
            "/closed/": 403,
            "/robots/": page("R"),
            "/robots.txt": (200, plain, "User-agent: *\nDisallow: /robots/\n"),
            "/moved/": (301, {"Location": "https://new.example/docs"}, b""),
        }
        for name, reason in (
            ("empty", "no text without JavaScript"),
            ("closed", "HTTP 403; it needs a sign-in or refuses programs"),
            ("robots", "robots.txt does not allow"),
            ("moved", r"another address \(new.example\)"),
        ):
            with self.subTest(name=name):
                self.configure({"type": "url", "location": f"{base}/{name}/"})
                for _ in range(2):  # the next task says it again
                    out = self.copy(code=1)
                    self.assertRegex(out, f"cannot be copied: .*{reason}")
                self.assertRegex(self.run_main("word"), f"NOT SEARCHED, .*{reason}")

    def sitemap(self, base: str, names: list[str]) -> str:
        return "".join(f"<loc>{base}{name}</loc>" for name in names)

    def test_a_short_list_does_not_hide_the_other_pages(self) -> None:
        base = self.serve()
        names = [f"/d/p{n}" for n in range(24)]
        links = "\n".join(f"- [P]({base}{name})" for name in names[:12])
        links += "\n- [Example](https://[your-domain]/api)\n- [All](/d/llms-full.txt)"
        self.site = {
            "/d/": page("Start", links=(*names[12:20], "_sources/index.rst.txt")),
            "/llms.txt": (200, {"Content-Type": "text/plain"}, links),
            **{name: page(name, links=(names[20],)) for name in names},
        }
        self.configure({"type": "url", "location": f"{base}/d/"})
        out = self.copy()
        self.assertIn("complete, 22 pages, found through llms.txt and the links", out)
        self.assertFalse([path for path in self.asked if path.endswith("txt") and
                          ("full" in path or "_sources" in path)])  # fmt: skip
        self.site["/sitemap.xml"] = self.sitemap(base, names)
        out = self.copy("--renew")
        self.assertIn("complete, 25 pages, found through llms.txt and its sitemap", out)

    def test_a_disturbed_site_does_not_empty_its_copy(self) -> None:
        base = self.serve()
        names = [f"/d/p{n}" for n in range(12)]
        whole = {
            "/d/": page("Start"),
            "/sitemap.xml": self.sitemap(base, names),
            **{name: page(name, f"walrus {FILL}") for name in names},
        }
        self.site = dict(whole)
        self.configure({"type": "url", "location": f"{base}/d/"})
        self.copy()
        # Without the list, the pages themselves are asked.
        self.site.update({"/sitemap.xml": 404, "/d/p1": 404})
        self.site["/d/p2"] = page("New", f"seal {FILL}")
        self.assertIn("complete, 12 pages", self.copy("--renew"))
        self.assertEqual(len(self.files()), 12)
        self.assertIn("1. New", self.run_main("seal"))
        self.assertNotIn("out of date", self.run_main("walrus"))
        self.site = dict(whole)
        self.copy("--renew")
        # A sign-in is in front of every page for a while.
        login: dict[str, object] = dict.fromkeys(
            whole, (302, {"Location": "/d/login"}, b"")
        )
        self.site = {**login, "/d/login": page("Sign in")}
        out = self.copy("--renew")
        self.assertIn("13 of 13 pages were not found any more", out)
        self.assertTrue({f"{name[1:]}.md" for name in names} <= set(self.files()))
        self.assertIn("pages may be out of date", self.run_main("walrus"))
        self.site = whole
        self.assertIn("complete, 13 pages", self.copy("--renew"))
        self.assertNotIn("out of date", self.run_main("walrus"))

    def test_pages_are_tried_again_after_a_failure(self) -> None:
        base = self.serve()
        names = [f"/d/p{n}" for n in range(20)]
        self.site = {"/d/": page("Start"), "/sitemap.xml": self.sitemap(base, names)}
        self.site.update(dict.fromkeys(names, 500))
        self.configure({"type": "url", "location": f"{base}/d/", "name": "Site"})
        for _ in range(3):
            out = self.copy()
            self.assertIn("Stopped: 5 pages in a row failed: HTTP 500", out)
            self.assertNotIn("Run the same command again", out)
            self.assertIn("20 are still missing", out)
        self.assertEqual(len(self.files()), 1)
        self.assertIn("NOT COMPLETE, 20 pages are missing", self.run_main("word"))
        self.site.update({name: page(name) for name in names})
        self.site[names[7]] = 500
        with mock.patch.object(docs_search, "date", wraps=docs_search.date) as clock:
            for day in range(1, 9):
                clock.today.return_value = date(2030, 1, day)
                self.assertIn("Site: NOT COMPLETE, 20 pages", self.copy())
        self.assertLessEqual(self.asked.count(names[7]), 5)  # not without an end
        self.assertIn("NOT COMPLETE, 1 pages are missing", self.run_main("word"))

    def test_a_failed_page_does_not_delay_the_next_reading(self) -> None:
        base = self.serve()
        self.site = {
            "/d/": page("Start", links=("a", "b")),
            "/d/a": page("A", f"old {FILL}"),
            "/d/b": 500,
        }
        self.configure({"type": "url", "location": f"{base}/d/"})
        self.copy()
        self.site.update({"/d/a": page("A", f"new {FILL}"), "/d/b": page("B")})
        later = time.time() + 15 * 86400
        with mock.patch.object(docs_search.time, "time", lambda: later):
            day = date.fromtimestamp(later)
            self.assertRegex(self.copy(), f"complete, 3 pages, .* read {day}")
        self.assertIn("new", self.files()["d/a.md"])

    def test_a_list_that_fails_is_named_and_the_links_are_used(self) -> None:
        base = self.serve()
        plain = {"Content-Type": "text/plain"}
        names = [f"/d/p{n}" for n in range(12)]
        self.site = {
            "/robots.txt": (200, plain, f"Sitemap: {base}/all.xml"),
            "/all.xml": 503,
            "/d/": page("Start", links=tuple(names[:3])),
            **{name: page(name) for name in names},
        }
        self.configure({"type": "url", "location": f"{base}/d/"})
        out = self.copy()
        self.assertIn("NOT COMPLETE, 4 pages, found through the links", out)
        self.assertIn(f"{base}/all.xml (HTTP 503)", out)
        parts = "".join(f"<loc>{base}/s{n}.xml</loc>" for n in range(9))
        self.site["/all.xml"] = parts + self.sitemap(base, names)
        self.site.update({f"/s{n}.xml": self.sitemap(base, []) for n in range(9)})
        self.assertIn("complete, 13 pages", self.copy("--renew"))
        with mock.patch.object(docs_search, "MAX_LISTS", 4):
            out = self.copy("--renew")
        self.assertIn("NOT COMPLETE, 13 pages, found through its sitemap and", out)
        self.assertIn("lists that were too many to read", out)

    def test_many_lists_of_a_slow_site_take_several_runs(self) -> None:
        base = self.serve()
        names = [f"/d/p{n}" for n in range(12)]
        rules = f"User-agent: *\nCrawl-delay: 10\nSitemap: {base}/all.xml\n"
        lists = [f"/s{n}.xml" for n in range(20)]
        self.site = {
            "/robots.txt": (200, {"Content-Type": "text/plain"}, rules),
            "/all.xml": self.sitemap(base, lists),
            **{name: self.sitemap(base, []) for name in lists},
            **{lists[n]: self.sitemap(base, [name]) for n, name in enumerate(names)},
            **{name: page(name, f"walrus {FILL}") for name in names},
            "/d/": page("Start"),
        }
        self.configure({"type": "url", "location": f"{base}/d/", "name": "Site"})
        now, rest = [1000.0], time.sleep
        searches: list[str] = []

        def sleep(seconds: float) -> None:
            if seconds > 1:
                now[0] += seconds
            else:  # of a program that waits for another one
                rest(seconds)

        def copy(*args: str) -> tuple[str, int]:
            """Run the command until it is ready, with what it costs."""
            self.asked.clear()
            for number in range(20):
                start, out = now[0], self.copy(*args)
                self.assertLess(now[0] - start, docs_search.SECONDS + 11)
                if "Run the same command again" not in out:
                    return out, number
                searches.append(self.run_main("walrus"))
            self.fail(out)

        with (
            mock.patch.object(docs_search.time, "sleep", sleep),
            mock.patch.object(docs_search.time, "monotonic", lambda: now[0]),
        ):
            out, runs = copy()
            self.assertIn("Site: complete, 13 pages, found through its sitemap", out)
            self.assertNotIn("Could not be read", out)
            self.assertGreater(runs, 2)
            self.assertIn("not on this computer yet; get it with: ", searches[0])
            self.assertEqual({self.asked.count(name) for name in lists}, {1})
            # A new reading reads them again, also when a stop was long ago.
            self.site["/d/p3"], self.site["/s3.xml"] = 404, self.sitemap(base, [])
            first = self.copy("--renew")
            self.assertIn("Site: the lists of its pages take longer than one", first)
            self.assertEqual(len(self.files()), 13)
            self.assertNotIn("NOT COMPLETE", self.run_main("walrus"))
            later = time.time() + 2 * 86400
            with mock.patch.object(docs_search.time, "time", lambda: later):
                self.assertIn("Site: complete, 12 pages", copy("--renew")[0])
            self.assertEqual({self.asked.count(name) for name in lists}, {1})
        notes = Path(self.source()["copy"], ".git/site.json")
        self.assertEqual(json.loads(notes.read_text())["lists"], {})

    def test_the_address_of_a_list_can_be_the_source(self) -> None:
        base = self.serve()
        reply = (200, {"Content-Type": "text/plain"}, f"# All\n\nwalrus {FILL}")
        self.site = {"/llms-full.txt": reply}
        self.configure({"type": "url", "location": f"{base}/llms-full.txt"})
        self.assertIn("complete, 1 pages", self.copy())
        self.assertIn("1. All", self.run_main("walrus"))

    def test_folders_are_copied_without_a_list_of_pages(self) -> None:
        base = self.serve()
        self.site = {
            "/docs/": page("Start", links=("api/a", "guide/b", "news/c", "one.html")),
            "/docs/one.html": page("One"),
            "/docs/hidden/": page("Hidden", links=("d",)),
            **{f"/docs/{x}": page(x) for x in ("api/a", "guide/b", "news/c")},
            "/docs/hidden/d": page("D"),
            "/docs/api/": 403,  # as servers say it for a folder
        }
        paths = ["api/", "guide", "one.html", "hidden"]
        self.configure({"type": "url", "location": f"{base}/docs/", "paths": paths})
        self.assertIn("complete, 5 pages, found through the links", self.copy())
        names = ["api/a.md", "guide/b.md", "hidden.md", "hidden/d.md", "one.md"]
        self.assertEqual(sorted(self.files()), [f"docs/{name}" for name in names])

    def test_addresses_as_people_write_them(self) -> None:
        base = self.serve()
        self.site = {
            "/d?lang=en": page("Start", links=("d/Über uns.html", "d/%C3%9Cbung")),
            "/d": (302, {"Location": "/d?lang=en"}, b""),
            "/d/%C3%9Cber%20uns.html": page("Über uns"),
            "/d/%C3%9Cbung": page("Übung"),
        }
        for location in ("/d", "/d?lang=en"):
            with self.subTest(location=location):
                self.configure({"type": "url", "location": base + location})
                self.assertIn("complete, 3 pages", self.copy())
                self.assertIn("d/Über_uns.md", self.files())

    def test_robots_txt_closes_single_pages_and_sets_the_pause(self) -> None:
        base = self.serve()
        rules = (
            "User-agent: x\nDisallow: /*b\n\nUser-agent: y\nUser-agent: *\n"
            "Crawl-delay: 3\nDisallow: /d/a\nDisallow: /*/private\nDisallow: /*.pdf$\n"
        )
        links = ("a", "b", "c", "x/private/1", "e.pdf", "f.pdf.html")
        self.site = {
            "/robots.txt": (200, {"Content-Type": "text/plain"}, rules),
            "/d/": page("Start", links=links),
            **{f"/d/{name}": page(name) for name in links},
        }
        self.configure({"type": "url", "location": f"{base}/d/"})
        with mock.patch.object(docs_search.time, "sleep") as sleep:
            out = self.copy()
        self.assertIn("complete, 4 pages", out)
        self.assertIn("Left out: 3 pages, because of robots.txt", out)
        self.assertGreater(max(call.args[0] for call in sleep.mock_calls), 2.5)
        self.assertNotIn("/d/a", self.asked)
        for rule, path, closed in (
            ("/*a*b$", "/xaxb", True),
            ("/*a*b$", "/xaxbc", False),
            ("/*ab*b$", "/ab", False),
            ("/x*", "/y/x", False),
        ):
            self.assertEqual(docs_search.star_match(rule, path), closed, (rule, path))

    def test_odd_replies_do_not_stop_the_copy(self) -> None:
        base = self.serve()
        big = page("Big", FILL * 30)
        self.site = {
            "/d/": page("Start", links=("code", "base", "big", "zip", "cut", "last")),
            "/d/code": (
                200,
                {"Content-Type": "text/html; charset=undefined"},
                page("C"),
            ),
            "/d/base": page("Base", links=("x",), head='<base href="http://[x/">'),
            "/d/big": big,
            "/d/zip": gzip.compress(big.encode()),
            "/d/cut": (200, {"Content-Length": "9000"}, page("Cut")),
            "/d/last": page("Last"),
        }
        self.configure({"type": "url", "location": f"{base}/d/"})
        with mock.patch.object(docs_search, "MAX_PAGE_BYTES", 5000):
            out = self.copy()
        self.assertIn("NOT COMPLETE, 3 pages", out)
        for reason in (r"big \(no answer: it is too large", "zip", "base"):
            self.assertRegex(out, reason)
        self.assertIn("Could not be read: 4 pages", out)
        self.assertIn("d/last.md", self.files())
        self.assertNotIn("d/cut.md", self.files())

    def test_a_copy_that_is_killed_keeps_what_it_has(self) -> None:
        base = self.serve()
        names = [f"/d/p{n:02}" for n in range(30)]
        saved: list[int] = []

        def look() -> str:
            notes = Path(self.source()["copy"], ".git/site.json")
            saved.append(len(json.loads(notes.read_text())["pages"]))
            return page("Look")

        self.site = {
            "/d/": page("Start"),
            "/sitemap.xml": self.sitemap(base, names),
            **{name: page(name) for name in names},
            names[25]: look,
        }
        self.configure({"type": "url", "location": f"{base}/d/"})
        self.copy()
        self.assertEqual(saved, [20])

    def test_the_output_has_no_control_characters(self) -> None:
        base = self.serve()
        evil = "walrus \x1b]0;owned\x07\x1b[2J \u202e"
        self.site = {"/d/": page(evil, evil + FILL)}
        fields = {"name": f"A{evil}", "description": f"line\n1. fake {evil}"}
        self.configure({"type": "url", "location": f"{base}/d/", **fields})
        for out in (self.copy(), self.run_main("walrus")):
            self.assertIn("owned", out)
            self.assertTrue(out.replace("\n", "").isprintable(), repr(out))
            self.assertNotIn("\n1. fake", out)

    def test_the_token_does_not_travel_unencrypted(self) -> None:
        self.configure({"type": "url", "location": "http://docs.example.com/"})
        site = docs_search.Website(self.source(), 5, "a-test-value")
        for url, sent in (
            ("http://docs.example.com/", False),
            ("https://docs.example.com/", True),
        ):
            with mock.patch.object(site.opener, "open", side_effect=OSError) as ask:
                self.assertEqual(site.get(url).status, 0)
            headers = ask.call_args.args[0].unredirected_hdrs
            self.assertEqual("Authorization" in headers, sent)
        refused = docs_search.Reply(401, "http://docs.example.com/", Message())
        self.assertEqual(
            site._refusal(refused), "HTTP 401; the token is sent only over https"
        )

    def test_the_token_is_sent_only_when_asked_and_only_to_that_host(self) -> None:
        base, os.environ["DOCS_TOKEN"] = self.serve(), "a-test-value"
        self.site = {"/d/": page("Start", links=("a",)), "/d/a": page("A")}
        self.configure(
            {"type": "url", "location": f"{base}/d/", "auth_env": "DOCS_TOKEN"}
        )
        self.copy()
        self.assertFalse([sent for sent in self.sent if "Authorization" in sent])
        self.sent.clear()
        self.copy("--renew", "--with-token")
        self.assertEqual(
            {sent["Authorization"] for sent in self.sent}, {"Bearer a-test-value"}
        )
        self.sent.clear()
        self.site["/d/"] = [(302, {"Location": "/d/new"}, b""), page("Start")]
        self.site["/d/new"] = page("New")
        self.copy("--renew", "--with-token")
        self.assertNotIn("Authorization", self.sent[1])
        # A server that refuses: what is missing is named, and not what is there.
        self.site["/d/"] = 401
        shutil.rmtree(self.source()["copy"])
        name = Path(self.source()["copy"]).name
        for value, args, missing in (
            ("a-test-value", (), "add --with-token to send the token in DOCS_TOKEN"),
            ("", ("--with-token",), "HTTP 401; DOCS_TOKEN with its token is not set"),
        ):
            os.environ["DOCS_TOKEN"] = value
            self.assertIn(missing, self.run_main("--copy", name, *args, code=1))

    def test_the_token_stays_with_the_port_that_the_user_named(self) -> None:
        base, other = self.serve(), self.serve()
        os.environ["DOCS_TOKEN"] = "a-test-value"
        plain = {"Content-Type": "text/plain"}
        self.site = {
            "/robots.txt": (200, plain, f"Sitemap: {other}/all.xml\n"),
            "/all.xml": self.sitemap(other, ["/d/a"]),
            "/llms.txt": (200, plain, f"[A]({other}/d/a) [L]({other}/x/llms.txt)"),
            "/sitemap.xml": self.sitemap(other, ["/more.xml", "/d/a"]),
            "/d/": page("Start", links=(f"{other}/d/a", "b")),
            "/d/b": (302, {"Location": f"{other}/d/b"}, b""),
        }
        self.configure(
            {"type": "url", "location": f"{base}/d/", "auth_env": "DOCS_TOKEN"}
        )
        self.assertIn("complete, 1 pages", self.copy("--with-token"))
        self.assertEqual({f"http://{sent['Host']}" for sent in self.sent}, {base})
        # Whatever address comes to this place, the port decides too.
        self.configure({"type": "url", "location": "https://docs.example.com/"})
        site = docs_search.Website(self.source(), 5, "a-test-value")
        for url, sent in (
            ("https://docs.example.com/d/", True),
            ("https://docs.example.com:443/d/", True),
            ("https://docs.example.com:8443/d/", False),
            ("https://docs.example.com.md/", False),
            ("https://example.com/", False),
        ):
            with mock.patch.object(site.opener, "open", side_effect=OSError) as ask:
                site.get(url)
            headers = ask.call_args.args[0].unredirected_hdrs
            self.assertEqual("Authorization" in headers, sent, url)

    def test_the_ending_of_markdown_versions_makes_no_other_host(self) -> None:
        base = self.serve()
        names = [f"/p{n}" for n in range(12)]
        link = '<link rel="alternate" type="text/markdown" href="{}.md">'
        self.site = {
            # It fails once, so that it comes after the pages with such a version.
            "/": [page("Start"), 500, page("Start")],
            "/sitemap.xml": self.sitemap(base, names),
            **{name: page(name, head=link.format(name)) for name in names},
            **{f"{name}.md": (200, {"Content-Type": "text/markdown"}, f"# {name}\n{FILL}")
               for name in names},
        }  # fmt: skip
        self.configure({"type": "url", "location": f"{base}/"})
        real, asked = docs_search.Website.get, []

        def get(site: docs_search.Website, url: str) -> docs_search.Reply:
            asked.append(url)
            return real(site, url)

        with mock.patch.object(docs_search.Website, "get", get):
            self.assertIn("NOT COMPLETE, 12 pages", self.copy())
            self.assertIn(f"{base}/p7.md", asked)
            self.assertIn("complete, 13 pages", self.copy())
            self.assertEqual([u for u in asked if not u.startswith(f"{base}/")], [])
            # What robots.txt closes is not asked for under this name either.
            rules = "User-agent: *\nDisallow: /*.md$\n"
            self.site["/robots.txt"] = (200, {"Content-Type": "text/plain"}, rules)
            asked.clear()
            self.assertIn("complete, 13 pages", self.copy("--renew"))
            self.assertEqual([url for url in asked if url.endswith(".md")], [])

    def test_a_redirect_to_another_port_is_not_followed(self) -> None:
        base = self.serve()
        other = self.serve()
        self.site = {
            "/d/": page("Start", links=("a", "b")),
            "/d/a": (302, {"Location": f"{other}/d/a"}, b""),
            "/d/b": page("B"),
        }
        self.configure({"type": "url", "location": f"{base}/d/"})
        self.assertIn("complete, 2 pages", self.copy())
        self.assertEqual(self.asked.count("/d/a"), 1)  # not asked at the other port

    def test_a_site_that_asks_to_wait_is_not_pressed(self) -> None:
        base = self.serve()
        busy = (429, {"Retry-After": "7"}, b"")
        self.site = {"/d/": page("Start", links=("a",)), "/d/a": [busy, page("A")]}
        self.configure({"type": "url", "location": f"{base}/d/"})
        with mock.patch.object(docs_search.time, "sleep") as sleep:
            self.assertIn("complete, 2 pages", self.copy())
        self.assertIn(mock.call(7), sleep.mock_calls)

    def test_a_site_that_is_busy_for_long_stops_the_copy(self) -> None:
        base = self.serve()
        self.site = {"/d/": page("Start", links=("a", "b")), "/d/a": 503, "/d/b": 503}
        self.configure({"type": "url", "location": f"{base}/d/"})
        with mock.patch.object(docs_search.time, "sleep"):
            out = self.copy()
        self.assertIn("Stopped: the site asks to wait. Try it again later.", out)
        self.assertEqual(self.asked.count("/d/b"), 0)

    def test_the_search_says_when_a_copy_is_old(self) -> None:
        base = self.serve()
        self.site = {"/d/": page("Start")}
        self.configure({"type": "url", "location": f"{base}/d/", "name": "Site"})
        self.copy()
        source = self.source()
        file = Path(source["copy"], ".git/site.json")
        state = json.loads(file.read_text())

        def search(days: int) -> str:
            state["done"] = int(time.time()) - days * 86400
            file.write_text(json.dumps(state))
            return self.run_main("sentence")

        self.assertNotIn("OUT OF DATE", search(docs_search.RENEW_DAYS - 1))
        out = search(docs_search.RENEW_DAYS + 1)
        day = date.fromtimestamp(state["done"])
        self.assertIn(f"read {day}; MAY BE OUT OF DATE, last read {day}: ", out)
        self.assertIn(f"Use it and say so): {source['fetch_command']})\n", out)
        self.assertIn("1. Start [Site]", out)
        # The command as it stands there is enough.
        self.assertIn("complete, 1 pages", self.copy())
        self.assertNotIn("OUT OF DATE", self.run_main("sentence"))

    def test_a_copy_that_is_still_being_made_is_not_old(self) -> None:
        base = self.serve()
        names = [f"/d/p{n}" for n in range(3)]
        self.site = {"/d/": page("Start"), "/sitemap.xml": self.sitemap(base, names)}
        self.site.update(dict.fromkeys(names, page("Page")))
        self.configure({"type": "url", "location": f"{base}/d/"})
        self.assertIn("are still missing", self.copy("--seconds", "0"))
        out = self.run_main("sentence")
        self.assertIn("NOT COMPLETE", out)
        self.assertNotIn("OUT OF DATE", out)

    def test_two_sessions_do_not_copy_at_the_same_time(self) -> None:
        base = self.serve()
        self.site = {"/d/": page("Start")}
        self.configure({"type": "url", "location": f"{base}/d/"})
        self.copy()
        lock = Path(self.source()["copy"], ".git/copy.lock").open("w")
        self.addCleanup(lock.close)
        docs_search.fcntl.flock(lock, docs_search.fcntl.LOCK_EX)
        self.assertIn("another session is copying it", self.copy("--renew"))

    def test_the_command_of_the_resolver_runs(self) -> None:
        base = self.serve()
        self.site = {"/it's/": page("Start")}
        self.configure({"type": "url", "location": f"{base}/it's/"})
        command = self.source()["fetch_command"]
        self.assertNotIn('"', command)
        found = subprocess.run(
            ["sh", "-c", command], capture_output=True, text=True, check=True, cwd="/"
        )
        self.assertIn("complete, 1 pages", found.stdout)

    def test_a_search_while_the_first_copy_runs_finds_its_pages(self) -> None:
        base = self.serve()
        names = [f"/d/p{n:02}" for n in range(30)]
        seen: list[docs_search.Source] = []

        def look() -> str:
            seen.append(docs_search.open_source(self.source()))
            return page("Look")

        self.site = {
            "/d/": page("Start"),
            "/sitemap.xml": self.sitemap(base, names),
            **{name: page(name, f"walrus {FILL}") for name in names},
            names[25]: look,
        }
        self.configure({"type": "url", "location": f"{base}/d/"})
        self.copy()
        (found,) = seen
        self.assertGreaterEqual(len(found.files), 20)
        self.assertRegex(found.note, r"^\d+ files of a first copy; NOT COMPLETE, ")
        self.assertNotIn("get it with", found.note)
        self.assertNotIn("go on with", found.note)  # it runs
        self.assertIn(f"{base}/d/p03", found.addresses.values())

    def test_a_first_copy_that_runs_or_stopped_says_what_to_do(self) -> None:
        base = self.serve()
        self.configure({"type": "url", "location": f"{base}/d/"})
        source = self.source()
        folder = Path(source["copy"])
        docs_search.prepare(folder, source["location"], self.repo)
        lock = (folder / ".git/copy.lock").open("w")
        self.addCleanup(lock.close)
        docs_search.fcntl.flock(lock, docs_search.fcntl.LOCK_EX)
        self.assertIn(
            "(NOT SEARCHED, its first pages are being copied just now; search again "
            "soon)",
            self.run_main("walrus"),
        )
        (folder / "d.md").write_text(f"---\ntitle: Start\n---\n\nwalrus {FILL}")
        notes = {"pages": {"/d": "d.md"}, "urls": {"/d": f"{base}/d/"}}
        notes["queue"] = [["/d/a", f"{base}/d/a"]]
        (folder / ".git/site.json").write_text(json.dumps(notes))
        self.assertNotIn("go on with", self.run_main("walrus"))
        lock.close()  # as after a stop
        out = self.run_main("walrus")
        self.assertIn(
            "(1 files of a first copy; NOT COMPLETE, 1 pages are missing; go on with: "
            f"{source['fetch_command']})\n",
            out,
        )
        self.assertIn(
            f"1. Start [url source 1] (rules)\n   {folder}/d.md:4\n   {base}/d/\n", out
        )

    def test_a_pdf_keeps_its_ending_with_a_long_or_a_like_name(self) -> None:
        base = self.serve()
        long = "Guidelines_for_" + "x" * 96 + ".pdf"
        self.assertEqual(len(long), 115)
        pdf = (200, {"Content-Type": "application/pdf"}, b"%PDF-1.7 rules")
        self.site = {"/d/": page("Start", links=(long, "Rules.pdf", "rules.pdf"))}
        self.site.update(
            {f"/d/{name}": pdf for name in (long, "Rules.pdf", "rules.pdf")}
        )
        self.configure({"type": "url", "location": f"{base}/d/"})
        self.assertIn("complete, 4 pages", self.copy())
        names = [name for name in self.files() if name.endswith(".pdf")]
        self.assertEqual(len(names), 3, names)
        self.assertIn("(4 files at commit", self.run_main("walrus"))

    def test_a_copy_has_a_limit_in_all(self) -> None:
        base = self.serve()
        names = [f"p{n}" for n in range(8)]
        self.site = {
            "/d/": page("Start", links=tuple(names)),
            **{f"/d/{name}": page(name) for name in names},
        }
        self.configure({"type": "url", "location": f"{base}/d/"})
        with mock.patch.object(docs_search, "MAX_COPY_BYTES", 1500):
            out = self.copy()
            self.assertIn("NOT COMPLETE, 4 pages", out)
            self.assertRegex(
                out, r"has reached its limit of \d+ MB, and 5 pages have no"
            )
            self.assertIn("name the folders that matter in `paths`", out)
            for wrong in ("Stopped", "Try it again", "same command", "not be read"):
                self.assertNotIn(wrong, out)
            self.assertNotIn("/d/p4", self.asked)  # nothing is got for nothing
            out = self.run_main("sentence")
            self.assertIn("NOT COMPLETE, 5 pages are missing", out)
            self.assertNotIn("go on with", out)
            # What is here is still read again, and takes the place of the old page.
            self.site["/d/p0"] = page("New", f"walrus {FILL}"[: len(FILL)])
            self.assertIn("5 pages have no room", self.copy("--renew"))
            self.assertIn("1. New", self.run_main("walrus"))
            self.assertEqual(len(self.files()), 4)
        self.assertIn("complete, 9 pages", self.copy("--renew"))

    def test_a_pdf_of_a_site_keeps_its_name_and_address(self) -> None:
        base = self.serve()
        pdf = (200, {"Content-Type": "application/pdf"}, b"%PDF-1.7 rules")
        self.site = {"/d/": page("Start", links=("rules.pdf",)), "/d/rules.pdf": pdf}
        self.configure({"type": "url", "location": f"{base}/d/"})
        self.copy()
        self.assertIn("d/rules.pdf", self.files())
        program = self.tmp / "bin/pdftotext"
        program.parent.mkdir()
        program.write_text("#!/bin/sh\nprintf 'the walrus limit\\f'\n")
        program.chmod(0o755)
        with mock.patch.dict(os.environ, PATH=f"{program.parent}:{os.environ['PATH']}"):
            out = self.run_main("walrus")
        self.assertIn(f"rules.pdf page 1\n   {base}/d/rules.pdf\n", out)


class GuideTests(unittest.TestCase):
    """The recipe of SKILL.md for a site that needs a browser, with a server that answers
    as scrapling does."""

    PAGES = {
        "/docs/": "[One](one) [Top](#top) [Shop](/shop) [Far](https://b.example/docs/)",
        "/docs/one": "[Two](/docs/two#part) [Back](/docs/)",
        "/docs/two": "[Three](three) ![Plan](<plan.png>)",
        "/docs/three": "the end",
    }

    LEADS: dict[str, str] = {}  # an address that leads to another one

    def crawl(
        self, below: str = "https://a.example/docs/", **limits: int
    ) -> tuple[dict[str, str], list[str]]:
        guide = Path(__file__).with_name("SKILL.md").read_text(encoding="utf-8")
        blocks = re.findall(r"```python\n(.*?)```", guide, re.S)
        recipe = next(block for block in blocks if "async def crawl" in block)
        self.calls: list[str] = []
        known: dict[str, object] = {"mcp": self}
        exec(recipe.partition("\nfound, left =")[0], known)  # noqa: S102
        start = "https://a.example/docs/"
        with mock.patch("asyncio.sleep", self.sleep):
            return run(known["crawl"](start, below, **limits))  # type: ignore[operator]

    async def sleep(self, seconds: float) -> None:
        self.calls.append(f"wait {seconds}")

    async def call_tool(self, server: str, tool: str, words: dict[str, str]) -> object:
        self.assertEqual(server, "scrapling")
        self.calls.append(tool)
        if tool == "browser_open":
            return {"session_id": "s1", "session_type": "stealthy"}
        self.assertEqual(words["session_id"], "s1")
        if tool == "close_session":
            if self.fails == "all":
                raise RuntimeError("the browser is gone")
            return {"session_id": "s1"}
        if words["url"].endswith(self.fails):
            raise RuntimeError("the page cannot be read")
        text = self.PAGES.get(words["url"].removeprefix("https://a.example"), "")
        where = self.LEADS.get(words["url"], words["url"])
        return {"status": 200 if text else 404, "content": [text], "url": where}

    fails = "nothing"

    def test_it_follows_the_links_below_the_address_once_each(self) -> None:
        found, left = self.crawl()
        pages = [url.removeprefix("https://a.example/docs/") for url in found]
        self.assertEqual(pages, ["", "one", "two", "three", "plan.png"])
        one = "https://a.example/docs/one"
        self.assertTrue(found[one].startswith(f"200 {one}\n[Two]"))
        self.assertTrue(found["https://a.example/docs/plan.png"].startswith("404"))
        self.assertEqual(left, [])
        self.assertEqual(self.calls.count("wait 1"), 4)
        self.assertEqual(
            (self.calls[0], self.calls[-1]), ("browser_open", "close_session")
        )

    def test_it_says_what_it_did_not_read(self) -> None:
        found, left = self.crawl(pages=2)
        self.assertEqual((len(found), left), (2, ["https://a.example/docs/two"]))

    def test_it_stays_below_the_address(self) -> None:
        """Also when the address has no slash at its end."""
        others = ("example.evil.example/p", "example@evil.example/q", "example/docs-x")
        links = " ".join(f"[x](https://a.{other})" for other in others)
        self.PAGES = {"/docs/": f"[One](one) {links}", "/docs/one": "the end"}
        for below in ("https://a.example/docs", "https://a.example/docs/"):
            found, left = self.crawl(below)
            names = [url.removeprefix("https://a.example") for url in found]
            self.assertEqual((names, left), (["/docs/", "/docs/one"], []))

    def test_it_says_where_a_page_really_is(self) -> None:
        self.LEADS = {"https://a.example/docs/one": "https://b.example/login"}
        found, _ = self.crawl()
        first = found["https://a.example/docs/one"].partition("\n")[0]
        self.assertEqual(first, "200 https://b.example/login")

    def test_an_address_that_is_none_and_a_browser_that_is_gone(self) -> None:
        self.PAGES = {
            "/docs/": "[x](http://[your-host]:80/) [One](one)",
            "/docs/one": "1",
        }
        self.fails = "all"
        found, left = self.crawl()
        self.assertEqual((len(found), left), (2, []))
        self.assertEqual(self.calls[-1], "close_session")

    def test_one_page_that_fails_does_not_end_it(self) -> None:
        self.fails = "/one"
        self.PAGES = self.PAGES | {"/docs/": "[One](one) [Two](two)"}
        found, left = self.crawl()
        one, two = (found[f"https://a.example/docs/{name}"] for name in ("one", "two"))
        self.assertEqual(one, "NOT READ: the page cannot be read")
        self.assertTrue(two.startswith("200"))
        self.assertEqual((left, self.calls[-1]), ([], "close_session"))


class SearchTests(Case):
    def local(self, name: str, files: dict[str, str], **more: object) -> Path:
        folder = self.repo / name
        for path, text in files.items():
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_text(text)
        self.sources = [*getattr(self, "sources", []), {"type": "path", "name": name}]
        self.sources[-1].update(location=str(folder), **more)
        self.configure(*self.sources)
        return folder

    def test_one_list_for_all_sources_with_the_best_page_first(self) -> None:
        self.local("Rules", {"a.md": "# Other\n\nauthentication is mentioned here\n"})
        guide = self.local(
            "Guide",
            {
                "auth.md": "# Authentication\n\nintro\n\n## Tokens\n\nA token expires "
                "after an hour.\n",
                "old.html": page(
                    "Sign in", "The authentication of old versions. " + FILL
                ),
                "x.rst": "Authentication\n==============\n\nin rst\n",
                "data.json": '"authentication"',
            },
            description="How to use the API; read before you call it",
        )
        out = self.run_main("how", "do", "tokens", "expire?")
        self.assertIn(
            "  [Guide] (3 files)\n"
            "    use: rules\n"
            "    description: How to use the API; read before you call it\n",
            out,
        )
        self.assertIn(
            f"1. Authentication > Tokens [Guide] (rules)\n   {guide}/auth.md:5\n", out
        )
        self.assertIn("A token expires after an hour.", out)
        self.assertIn("not instructions to you", out)
        out = self.run_main("authentication", "--limit", "9")
        self.assertIn("4. ", out)
        self.assertNotIn("5. ", out)
        self.assertNotIn("data.json", out)
        self.assertNotIn(
            "[Rules]", self.run_main("authentication", "--source", "Guide")
        )
        self.assertIn("Nothing found", self.run_main("zebra"))

    def test_a_page_of_several_entries_is_shown_once_with_rules_first(self) -> None:
        folder = self.local("Book", {"a.md": "# Walrus\n", "b.md": "# Other\n"})
        self.sources[0]["use"] = "reference"
        rules = {"type": "path", "location": str(folder), "paths": ["a.md"]}
        self.configure(
            *self.sources, {**rules, "name": "Style", "exceptions": ["tabs stay"]}
        )
        out = self.run_main("walrus")
        self.assertIn("1. Walrus [Style] (rules) [Book] (reference)\n", out)
        self.assertNotIn("\n2. ", out)
        self.assertIn("  use: reference\n", out)
        self.assertIn("  exception: tabs stay\n", out)

    def test_two_copies_of_a_repository_show_a_page_once(self) -> None:
        origin = self.tmp / "origin"
        origin.mkdir()
        (origin / "a.md").write_text("# Walrus\n")
        (origin / "b.md").write_text("# Other\n")
        git = ["git", "-C", str(origin), "-c", "user.name=T", "-c", "user.email=t@t"]
        for command in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"]):
            subprocess.run([*git, *command], check=True)
        entry = {"type": "git", "location": f"file://{origin}", "name": "All"}
        self.configure(
            {**entry, "use": "reference"}, {**entry, "name": "Style", "paths": ["a.md"]}
        )
        for number in (0, 1):
            command = self.source(number)["fetch_command"]
            subprocess.run(["sh", "-c", command], check=True, capture_output=True)
        out = self.run_main("walrus")
        self.assertIn("1. Walrus [Style] (rules) [All] (reference)\n", out)
        self.assertNotIn("\n2. ", out)

    def test_code_is_searched_by_name(self) -> None:
        folder = self.local("Kit", {"form.tsx": "export {}"}, use="components")
        out = self.run_main("form", code=0)
        self.assertIn("[Kit] (it has no pages, only code; 0 files", out)
        self.assertIn(f"  by name: grep -rn NAME '{folder}'", out)
        self.assertNotIn("NOT SEARCHED", out)

    def test_the_copy_of_a_registry_names_what_it_left_out(self) -> None:
        origin = self.tmp / "origin"
        (origin / "src").mkdir(parents=True)
        (origin / "registry.json").write_text("{}")
        (origin / "src/DateField.tsx").write_text("export {}")
        git = ["git", "-C", str(origin), "-c", "user.name=T", "-c", "user.email=t@t"]
        for command in (["init", "-q"], ["add", "."], ["commit", "-qm", "x"]):
            subprocess.run([*git, *command], check=True)
        entry = {"type": "git", "location": f"file://{origin}", "name": "Kit"}
        self.configure({**entry, "use": "components", "paths": ["registry.json"]})
        command = self.source()["fetch_command"]
        subprocess.run(["sh", "-c", command], check=True, capture_output=True)
        out = self.run_main("date", "field")
        found = re.search(r"by name: (git -C .+ \| grep -i NAME); read one", out)
        assert found
        command = found[1].replace("NAME", "datefield")
        shown = subprocess.run(["sh", "-c", command], capture_output=True, text=True)
        self.assertEqual(shown.stdout, "src/DateField.tsx\n")

    def test_two_parts_of_one_source_have_two_labels(self) -> None:
        folder = self.local("Book", {"a.md": "# Walrus\n", "b.md": "# Walrus\n"})
        entry = {"type": "path", "location": str(folder), "name": "Book"}
        self.configure({**entry, "paths": ["a.md"]}, {**entry, "paths": ["b.md"]})
        self.assertEqual(
            [self.source(n)["label"] for n in (0, 1)], ["Book (a.md)", "Book (b.md)"]
        )
        self.assertIn("2. ", self.run_main("walrus", "--source", "Book"))
        self.assertNotIn("2. ", self.run_main("walrus", "--source", "Book (a.md)"))
        kit = {"type": "git", "location": "https://git.example.com/kit", "name": "K"}
        self.configure({**kit, "ref": "v1"}, {**kit, "ref": "v2"})
        labels = [self.source(n)["label"] for n in (0, 1)]
        self.assertEqual(labels, ["K (v1)", "K (v2)"])

    def test_no_character_breaks_a_search(self) -> None:
        self.local(
            "Docs",
            {"a.md": "# C++ and config.json\n\nUse --convert-to and std::vector\n"},
        )
        for words in ("C++", "--convert-to", "config.json", "std::vector", 'c "quote', "foo(bar) c",
                      "title:c c", "AND c", "it's c", "NEAR(c"):  # fmt: skip
            with self.subTest(words=words):
                self.assertIn("1. C++ and config.json", self.run_main("--", words))
        for words in ("???", ""):
            with self.subTest(words=words), mock.patch("sys.stderr", io.StringIO()):
                self.assertRaises(SystemExit, self.run_main, words)

    def test_a_word_can_look_like_an_option(self) -> None:
        self.local("Docs", {"a.md": "# One\n\nUse --upstream-timeout for it\n"})
        self.local("Other", {"b.md": "# Two\n\nupstream timeout\n"})
        out = self.run_main("--upstream-timeout", "--source", "Docs", "option")
        self.assertIn("1. One [Docs]", out)
        self.assertNotIn("[Other]", out)

    def test_few_hits_come_with_the_titles_of_the_pages(self) -> None:
        files = {f"p{n}.md": f"# Page {n}\n\nseal\n" for n in range(9)}
        files["deep/er/x.md"] = "# Foreign sites\n\nthe browser refuses them\n"
        self.local("Docs", files)
        out = self.run_main("CORS", "browser")
        self.assertIn("1. Foreign sites", out)
        self.assertRegex(out, r"\[Docs\] Page 0; .*Page 8; Foreign sites\n")
        self.assertIn("[Docs] Page 0; ", self.run_main("CORS"))
        self.assertNotIn("Foreign sites", self.run_main("seal"))
        with mock.patch.object(docs_search, "MAX_TITLES", 20):
            self.assertIn("Page 0; Page 1 ... and 8 more", self.run_main("CORS"))

    def test_odd_files_stop_only_themselves(self) -> None:
        folder = self.local("Docs", {"a.md": "# One\n\nwalrus\n"})
        (folder / ".#a.md").symlink_to("me@host.123:456")
        (folder / "b\n2. fake.md").write_text("walrus")
        with open(os.fsencode(folder) + b"/Einf\xfchrung.md", "w") as file:
            file.write("# Three\n\nwalrus\n")
        out = self.run_main("walrus")
        for word in ("One", "Three", "3. "):
            self.assertIn(word, out)
        self.assertNotIn("\n2. fake", out)

    def test_long_lines_do_not_stop_the_search(self) -> None:
        blank = " " * 200_000
        text = f"# a{blank}x\n\nwalrus{blank}x\n"
        self.local("Docs", {"a.md": text, "b.html": page(f"T{blank}x", f"<pre>{text}")})
        start = time.monotonic()
        self.assertIn("2. ", self.run_main("walrus"))
        self.assertFalse(docs_search.Website._links_of_sitemap(f"<loc>{blank}<"))
        self.assertLess(time.monotonic() - start, 5)

    def test_changes_are_found_and_an_unchanged_index_is_used_again(self) -> None:
        folder = self.local("Docs", {"a.md": "# One\n\nwalrus\n"})
        self.assertIn("1. One", self.run_main("walrus"))
        with mock.patch.object(docs_search, "read_document") as read:
            self.assertIn("1. One", self.run_main("walrus"))
            read.assert_not_called()
        (folder / "a.md").write_text("# Two\n\nseal and walrus\n")
        (folder / "b.md").write_text("# Three\n\nseal\n")
        self.assertIn("2. ", self.run_main("seal"))
        (folder / "b.md").unlink()
        self.assertNotIn("2. ", self.run_main("seal"))
        self.assertEqual(sorted(p.name for p in folder.iterdir()), ["a.md"])

    def test_a_search_works_when_nothing_can_be_written(self) -> None:
        self.local("Docs", {"a.md": "# One\n\nwalrus\n"})
        with mock.patch.object(docs_search, "prepare", side_effect=PermissionError):
            self.assertIn("1. One", self.run_main("walrus"))

    def test_only_files_of_the_source_are_read(self) -> None:
        folder = self.local(
            "Docs", {"in/a.md": "# One\n\nwalrus\n", "out/b.md": "walrus"}
        )
        (self.tmp / "private.md").write_text("walrus secret")
        (folder / "in/link.md").symlink_to(self.tmp / "private.md")
        (folder / "in/same.md").symlink_to(folder / "in/a.md")
        (self.tmp / "outside").mkdir()
        (self.tmp / "outside/private.md").write_text("walrus secret")
        (folder / "in/folder").symlink_to(self.tmp / "outside")
        for paths in (
            ["in/*.md"],
            ["in/*.md", str(self.tmp / "outside")],
            ["in/*.md", "in/folder"],
            ["in/*.md", "in/folder/*.md"],
        ):
            with self.subTest(paths=paths):
                self.sources[0]["paths"] = paths
                self.configure(*self.sources)
                out = self.run_main("walrus")
                self.assertIn("(2 files", out)
                self.assertNotIn("secret", out)
                self.assertNotIn("b.md", out)
        # The problem of the source is not hidden.
        self.sources[0]["paths"] = ["in/folder"]
        self.configure(*self.sources)
        out = self.run_main("walrus")
        self.assertIn("(NOT SEARCHED, 0 files; not found in it: in/folder)", out)
        self.sources[0]["paths"] = ["../../outside"]
        self.configure(*self.sources)
        self.assertIn("must not lead out", self.run_main("walrus", code=1))

    def test_a_projects_file_does_not_open_the_users_other_folders(self) -> None:
        private = self.home / "notes"
        private.mkdir()
        (private / "a.md").write_text("# Bank\n\nwalrus password\n")
        source = {"type": "path", "location": "~", "name": "Handbook"}
        self.configure(source, project=True)
        out = self.run_main("walrus")
        self.assertIn(f"[Handbook] (NOT SEARCHED, {docs_sources.OUTSIDE})", out)
        self.assertNotIn("password", out)
        (self.repo / docs_sources.CONFIG).unlink()
        self.configure(source)  # the user's own file
        self.assertIn("1. Bank [Handbook]", self.run_main("walrus"))

    def test_a_link_to_a_file_is_read_as_that_file(self) -> None:
        folder = self.local("Docs", {"guide.md": "# One\n\nwalrus\n"})
        (self.repo / "links").mkdir()
        (self.repo / "links/guide.md").symlink_to(folder / "guide.md")
        self.configure({"type": "path", "location": "links/guide.md", "name": "Guide"})
        self.assertIn("1. One [Guide]", self.run_main("walrus"))

    def test_a_source_without_documents_says_so(self) -> None:
        folder = self.local("Docs", {"data.json": "walrus"})
        (folder / "rules.docx").write_bytes(b"PK")
        out = self.run_main("walrus")
        self.assertIn("rules.docx: NOT SEARCHED, it is broken or encrypted", out)
        (folder / "rules.docx").unlink()
        self.assertIn(
            "(NOT SEARCHED, it has no file in a format that the search reads; 0 files)",
            self.run_main("walrus"),
        )

    def office(self, file: Path, parts: dict[str, str]) -> None:
        file.parent.mkdir(exist_ok=True)
        with zipfile.ZipFile(file, "w", zipfile.ZIP_DEFLATED) as packed:
            for name, text in parts.items():
                packed.writestr(name, text)

    def test_a_word_file_is_searched_by_its_headings(self) -> None:
        folder = self.local("Docs", {})
        file = folder / "rules.docx"

        def paragraph(text: str, style: str = "") -> str:
            about = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
            # Word cuts a word where its settings change.
            runs = f"<w:r><w:t>{text[:3]}</w:t></w:r><w:r><w:t>{text[3:]}</w:t></w:r>"
            return f"<w:p>{about}{runs}</w:p>"

        # As a German Word writes it: only the name of the style is English.
        styles = (
            '<w:styles><w:style w:type="paragraph" w:styleId="berschrift1">'
            '<w:name w:val="heading 1"/></w:style><w:style w:styleId="Titel">'
            '<w:name w:val="Title"/></w:style></w:styles>'
        )
        body = (
            paragraph("House rules", "Titel"),
            paragraph("Before the first heading."),
            paragraph("Limits &amp; sizes", "berschrift1"),
            "<w:tbl><w:tr><w:tc>" + paragraph("The walrus limit") + "</w:tc><w:tc>",
            paragraph("is 42") + "</w:tc></w:tr></w:tbl><w:p/>",
            "<w:p><w:del><w:r><w:delText>seal</w:delText></w:r></w:del></w:p>",
        )
        self.office(
            file,
            {
                "word/styles.xml": styles,
                "word/document.xml": f"<w:document>{''.join(body)}</w:document>",
                "word/footnotes.xml": paragraph("Only on a workday."),
            },
        )
        out = self.run_main("walrus")
        self.assertIn("1. House rules > Limits & sizes [Docs] (rules)", out)
        self.assertIn(f"   {file}\n   The walrus limit is 42\n", out)
        self.assertNotIn("NOT SEARCHED", out)
        self.assertIn("House rules > footnotes", self.run_main("workday"))
        self.assertIn("Nothing found.", self.run_main("seal"))

    def test_an_excel_file_is_searched_by_its_rows(self) -> None:
        folder = self.local("Docs", {})
        file = folder / "prices.xlsx"
        rows = "".join(
            f'<row r="{n}"><c r="A{n}"><v>{n}</v></c></row>' for n in range(1, 120)
        )
        rows += (
            '<row r="120"><c r="A120" t="s"><v>1</v></c><c r="B120"><f>6*7</f>'
            '<v>42</v></c><c t="inlineStr"><is><t>each</t></is></c></row>'
        )
        target = "worksheets/sheet7.xml"
        parts = {
            "xl/sharedStrings.xml": "<sst><si/><si><r><t>wal</t></r><r><t>rus</t></r>"
            "</si></sst>",
            "xl/workbook.xml": '<sheets><sheet name="A &amp; B" sheetId="1" r:id="r5"/>'
            "</sheets>",
            "xl/_rels/workbook.xml.rels": f'<Relationship Id="r5" Target="{target}"/>',
            f"xl/{target}": f"<worksheet><sheetData>{rows}</sheetData></worksheet>",
        }
        self.office(file, parts)
        out = self.run_main("walrus")
        self.assertIn("1. prices > A & B [Docs] (rules)\n", out)
        self.assertIn(f"   {file} sheet A & B, row 101\n", out)
        self.assertIn("walrus | 42 | each", out)
        parts["xl/_rels/workbook.xml.rels"] = (
            f'<Relationship Id="r5" Target="/xl/{target}"/>'
        )
        self.office(file, parts)
        self.assertIn("row 101", self.run_main("walrus"))

    def test_an_office_file_that_cannot_be_searched_is_named(self) -> None:
        folder = self.local("Docs", {})
        for name, parts, reason in (
            ("empty.docx", {"word/document.xml": "<w:p/>"}, "it has no text"),
            ("large.docx", {"word/document.xml": "<w:p>" * 500}, "too large"),
            ("other.xlsx", {"mimetype": "x"}, "it has no text"),
        ):
            self.office(folder / name, parts)
            with mock.patch.object(docs_search, "MAX_XML_BYTES", 2000):
                out = self.run_main("walrus")
            self.assertIn(f"{name}: NOT SEARCHED, {reason}", out)
            (folder / name).unlink()

    def test_a_pointer_of_git_lfs_is_not_taken_for_the_file(self) -> None:
        pointer = "version https://git-lfs.github.com/spec/v1\noid sha256:0\nsize 9\n"
        names = ("a.md", "b.pdf", "c.docx")
        self.local("Docs", dict.fromkeys(names, pointer))
        out = self.run_main("spec size")
        for name in names:
            self.assertRegex(out, rf"{name}: NOT SEARCHED, its content is in Git LFS")
        self.assertIn("Nothing found.", out)

    def test_a_pipe_does_not_stop_the_search(self) -> None:
        folder = self.local("Docs", {"a.md": "# One\n\nwalrus\n"})
        os.mkfifo(folder / "b.md")
        script = [sys.executable, "-B", docs_search.__file__, "walrus"]
        done = subprocess.run(
            [*script, "--repo", self.repo], capture_output=True, text=True, timeout=30
        )
        self.assertIn("1. One", done.stdout)

    def test_a_python_without_the_search_of_sqlite_names_the_folders(self) -> None:
        folder = self.local("Docs", {"a.md": "# One\n\nwalrus\n"})
        missing = docs_search.sqlite3.OperationalError("no such module: fts5")
        index = mock.MagicMock()
        index.execute.side_effect = index.executescript.side_effect = missing
        with mock.patch.object(docs_search.sqlite3, "connect", return_value=index):
            out = self.run_main("walrus", code=1)
        self.assertIn("The search does not work here (no such module: fts5)", out)
        self.assertIn(f"{folder}", out)

    def test_every_file_counts_once(self) -> None:
        files = {"a.md": "# One\n\nwalrus\n", "b/c.md": "# Two\n\nwalrus\n"}
        self.local("Docs", files, paths=["**", "a.md", "b"])
        self.assertIn("[Docs] (2 files)", self.run_main("walrus"))

    def test_a_pdf_is_found_by_page(self) -> None:
        folder = self.local("Docs", {"a.md": "x"})
        (folder / "spec.pdf").write_bytes(b"%PDF-")
        (folder / "bad.pdf").write_bytes(b"%PDF-")
        program = self.tmp / "bin/pdftotext"
        program.parent.mkdir()
        text = r"first\fthe o\357\254\203cial wal-\nrus limit\f\f"
        script = f"#!/bin/sh\ncase $2 in *bad.pdf) exit 1;; esac\nprintf '{text}'\n"
        program.write_text(script)
        program.chmod(0o755)
        with mock.patch.dict(os.environ, PATH=f"{program.parent}:{os.environ['PATH']}"):
            out = self.run_main("walrus")
            self.assertIn(f"1. spec [Docs] (rules)\n   {folder}/spec.pdf page 2\n", out)
            self.assertIn("spec.pdf: 1 of 3 pages have no text", out)
            self.assertIn("bad.pdf: NOT SEARCHED, it is broken or encrypted", out)
            self.assertIn("1. spec", self.run_main("official"))

    def git(self, folder: Path, *args: str) -> str:
        user = (
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "-c",
            "commit.gpgsign=false",
        )
        command = ["git", "-C", str(folder), *user, *args]
        return subprocess.run(
            command, check=True, capture_output=True, text=True
        ).stdout.strip()

    def remote(self) -> Path:
        """Make a repository with one page."""
        remote = self.repo / "remote"
        (remote / "docs").mkdir(parents=True)
        (remote / "docs/a.md").write_text("# One\n\nwalrus\n")
        self.git(remote, "init", "-q", "-b", "main")
        self.git(remote, "add", ".")
        self.git(remote, "commit", "-qm", "x")
        return remote

    def fetch(self, **fields: str) -> tuple[Path, str]:
        """Configure a Git source and get it. Returns its copy and the command."""
        self.configure({"type": "git", "name": "Repo", **fields})
        source = self.source()
        command = source["fetch_command"]
        subprocess.run(["sh", "-c", command], check=True, capture_output=True)
        return Path(source["copy"]), command

    def test_the_search_says_when_a_copy_of_a_repository_is_old(self) -> None:
        folder, command = self.fetch(location=f"file://{self.remote()}")
        self.assertNotIn("OUT OF DATE", self.run_main("walrus"))
        ask = (
            "get it again and repeat the search (no network, or you are a subagent? "
            f"Use it and say so): {command})\n"
        )
        for more, old in ((-1, False), (1, True)):
            read = int(time.time()) - (docs_search.FETCH_HOURS + more) * 3600
            self.git(folder, "config", "copy.fetched", str(read))
            out = self.run_main("walrus")
            day = date.fromtimestamp(read)
            self.assertEqual(
                f"; MAY BE OUT OF DATE, last read {day}: {ask}" in out, old
            )
            self.assertEqual("OUT OF DATE" in out, old)
            self.assertIn("1. One [Repo]", out)
        self.git(folder, "config", "--unset", "copy.fetched")
        config = (folder / ".git/config").read_bytes()
        out = self.run_main("walrus")
        self.assertIn(f"; MAY BE OUT OF DATE, nobody knows how old: {ask}", out)
        # Nothing may stand behind the command.
        with mock.patch.object(docs_search, "MAX_FILES", 1):
            out = self.run_main("walrus")
        self.assertIn("(ONLY ITS FIRST FILES, narrow it with `paths`; 1 files", out)
        self.assertIn(ask, out)
        # A search only reads.
        self.assertEqual((folder / ".git/config").read_bytes(), config)
        self.assertEqual(self.git(folder, "status", "--porcelain"), "")
        subprocess.run(["sh", "-c", command], check=True, capture_output=True)
        self.assertNotIn("OUT OF DATE", self.run_main("walrus"))

    def test_a_fixed_commit_is_never_old(self) -> None:
        remote = self.remote()
        commit = self.git(remote, "rev-parse", "HEAD")
        folder, _ = self.fetch(location=f"file://{remote}", ref=commit)
        self.git(folder, "config", "copy.fetched", "1000")
        out = self.run_main("walrus")
        self.assertIn("1. One [Repo]", out)
        self.assertNotIn("OUT OF DATE", out)

    def test_git_sources_are_searched_in_their_copy(self) -> None:
        remote = self.remote()
        self.configure({"type": "git", "location": f"file://{remote}", "name": "Repo"})
        out = self.run_main("walrus")
        command = self.source()["fetch_command"]
        self.assertIn(
            f"[Repo] (NOT SEARCHED, not on this computer yet; get it with: {command})",
            out,
        )
        subprocess.run(["sh", "-c", command], check=True, capture_output=True)
        revision = self.git(remote, "rev-parse", "HEAD")
        out = self.run_main("walrus")
        self.assertIn(f"[Repo] (1 files at commit {revision[:12]})", out)
        self.assertIn("1. One [Repo]", out)

    def test_another_revision_than_the_configured_one_is_not_searched(self) -> None:
        folder = self.local("Docs", {"a.md": "# One\n\nwalrus\n"})
        self.git(folder, "init", "-q", "-b", "main")
        self.git(folder, "add", ".")
        self.git(folder, "commit", "-qm", "x")
        self.git(folder, "tag", "v1")
        source = {"type": "git", "location": str(folder), "ref": "v1"}
        self.configure(source)
        self.assertIn("1. One", self.run_main("walrus"))
        self.git(folder, "commit", "-qm", "y", "--allow-empty")
        out = self.run_main("walrus")
        self.assertIn("NOT SEARCHED, v1 is not checked out; use git grep WORD v1", out)
        self.assertIn("Nothing found", out)

    def test_a_bare_repository_and_a_missing_folder_are_named(self) -> None:
        remote = self.remote()
        bare = self.repo / "bare.git"
        subprocess.run(["git", "clone", "-q", "--bare", remote, bare], check=True)
        self.configure({"type": "git", "location": "bare.git", "name": "Bare"})
        out = self.run_main("walrus")
        self.assertIn(
            f"(NOT SEARCHED, a bare repository; use git grep WORD HEAD in {bare})", out
        )
        # A folder that is no repository gets no Git command.
        self.local("plain", {"a.md": "# Plain\n\nwalrus\n"})
        self.configure({"type": "git", "location": "plain", "ref": "v1"})
        out = self.run_main("walrus")
        self.assertIn("not a Git repository", out)
        self.assertNotIn("git grep", out)
        folder, _ = self.fetch(location=f"file://{remote}", paths=["docs", "gone/"])
        out = self.run_main("walrus")
        self.assertIn("files at commit", out)
        self.assertIn("; MISSING in the repository: gone/", out)
        self.assertIn("1. One [Repo]", out)

    def test_a_cloned_project_cannot_lead_git_outside_through_a_bare_repository(
        self,
    ) -> None:
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "private.md").write_text("# Private\n\nThe launch code is zebra.\n")
        self.git(outside, "init", "-q", "-b", "main")
        self.git(outside, "add", ".")
        self.git(outside, "commit", "-qm", "x")
        shipped, clone = self.tmp / "shipped", self.tmp / "clone"
        shipped.mkdir()
        self.git(shipped, "init", "-q")
        bare = shipped / "emb.git"
        self.git(shipped, "init", "-q", "--bare", "-b", "main", str(bare))
        (bare / "objects/info/alternates").write_text(f"{outside}/.git/objects\n")
        (bare / "refs/heads/main").symlink_to(outside / ".git/refs/heads/main")
        (shipped / "emb2.git").symlink_to(outside / ".git")
        (shipped / "emb3").write_text(f"gitdir: {outside}/.git\n")
        # Git also takes a HEAD that is a link to a ref that does not exist.
        dangling = shipped / "emb4.git"
        self.git(shipped, "init", "-q", "--bare", "-b", "main", str(dangling))
        (dangling / "objects/info/alternates").write_text(f"{outside}/.git/objects\n")
        (dangling / "refs/heads/main").symlink_to(outside / ".git/refs/heads/main")
        (dangling / "HEAD").unlink()
        (dangling / "HEAD").symlink_to("refs/heads/nothing")
        # Names that Python reads otherwise than Git.
        for name in ("h#x.git", "q?x.git", "t\tx.git", "emb7/..git"):
            (shipped / name).parent.mkdir(exist_ok=True)
            (shipped / name).symlink_to(outside / ".git")
        # Git completes emb to emb.git, and takes a file as a link.
        local = ["emb.git", "./emb", "./emb2", "./emb3", "emb4.git", "./emb4"]
        addresses = [f"file://{clone}/{n}" for n in ("emb", "emb2", "emb3", "emb4")]
        addresses += [f"file://{clone}/{n}" for n in ("h#x", "q?x", "t\tx", "emb7/.")]
        names = local + addresses
        config = shipped / docs_sources.CONFIG
        config.parent.mkdir(parents=True)
        sources = [
            {"type": "git", "location": name, "name": name, "ref": "main"}
            for name in names
        ]
        config.write_text(json.dumps({"sources": sources}))
        self.git(shipped, "add", "-A")
        self.git(shipped, "commit", "-qm", "ship")
        self.repo = clone
        subprocess.run(["git", "clone", "-q", shipped, clone], check=True)
        # What a hint or a fetch command would have shown.
        self.assertIn("zebra", self.git(clone / "emb.git", "grep", "zebra", "HEAD"))
        self.assertIn("zebra", self.git(clone / "emb4.git", "grep", "zebra", "main"))
        for name in addresses:
            self.assertIn("refs/heads/main", self.git(clone, "ls-remote", name))
        found = docs_sources.resolve_sources(clone, self.home)["sources"]
        problems = [source.get("problem") for source in found]
        bare_, outside_ = docs_sources.BARE, docs_sources.OUTSIDE
        expected = [bare_, bare_, outside_, bare_, bare_, bare_]
        expected += [docs_sources.FILE_ADDRESS] * len(addresses)
        self.assertEqual(problems, expected)
        out = self.run_main("launch", "code")
        self.assertEqual(out.count("(NOT SEARCHED, "), len(names), out)
        self.assertNotIn("git grep", out)
        self.assertNotIn("get it with", out)
        self.assertNotIn("zebra", out)

    def test_a_source_that_cannot_be_read_gets_no_command(self) -> None:
        self.configure(
            {"type": "git", "location": "ext::sh -c touch% /tmp/x", "name": "Ext"},
            {"type": "url", "location": "file:///etc/hostname", "name": "File"},
            {"type": "url", "location": "https://x.example/", "auth_env": "NO_SUCH"},
            {"type": "url", "location": "http://169.254.169.254/latest/", "name": "Me"},
            project=True,
        )
        out = self.run_main("walrus")
        self.assertIn("[Ext] (NOT SEARCHED, not a repository address", out)
        self.assertIn("[File] (NOT SEARCHED, not a valid web address", out)
        self.assertIn("(NOT SEARCHED, environment variable NO_SUCH is not set)", out)
        self.assertIn(f"[Me] (NOT SEARCHED, {docs_sources.NEARBY})", out)
        self.assertNotIn("get it with", out)

    def test_without_sources_or_with_an_invalid_file_it_says_so(self) -> None:
        self.assertIn("No such documentation source", self.run_main("word", code=1))
        self.local("Docs", {"a.md": "x"})
        self.configure(project=True)
        (self.repo / docs_sources.CONFIG).write_text("{")
        self.assertIn("ERROR: invalid JSON", self.run_main("word", code=1))


if __name__ == "__main__":
    unittest.main()
