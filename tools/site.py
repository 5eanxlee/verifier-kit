#!/usr/bin/env python3
"""Build the source of the documentation site into a folder.

The site's pages are the repository's own documents, so nothing is written
twice. Beside them the folder gets what programs read: ``docs.json`` for the
documentation's MCP server, ``llms.txt`` and ``llms-full.txt`` for assistants
that read a site directly, and the server itself as ``mcp.py``.

    python3 tools/site.py site

GitHub Pages then builds the folder with Jekyll. Nothing here is committed.
"""

from __future__ import annotations

import argparse
import json
import posixpath
import re
import shutil
from pathlib import Path
from urllib.parse import urlsplit

URL = "https://5eanxlee.github.io/verifier-kit/"
REPOSITORY = "https://github.com/5eanxlee/verifier-kit"
SUMMARY = "A grading kit for agent tasks that run on Harbor."
# name, source, title, what the page holds
PAGES = (
    ("index", "README.md", "Overview", "What the kit provides, what it guarantees and how a task takes it."),
    ("quickstart", "docs/quickstart.md", "Quick start", "A first task on the kit, step by step."),
    ("concepts", "docs/concepts.md", "Concepts", "How a run is collected, graded and scored, and why."),
    ("reference", "docs/reference.md", "Reference", "Every setting, command, function and file, in full."),
    ("changelog", "CHANGELOG.md", "Changelog", "What changed in each release."),
    ("contributing", "CONTRIBUTING.md", "Contributing", "How to work on the kit itself."),
)
MAIN = ("index", "quickstart", "concepts", "reference")

_LINK = re.compile(r"(\]\()([^)\s]+)(\))")
_FENCE = re.compile(r"^[ \t]*(```|~~~)")
_CONFIG = """\
title: verifier-kit
description: {summary}
theme: jekyll-theme-primer
url: {origin}
baseurl: {path}
"""


def address(name: str, base: str) -> str:
    return base if name == "index" else f"{base}{name}.html"


def relink(text: str, source: str, root: Path, base: str | None) -> str:
    """Point a document's relative links at the site's pages, or at the repository for anything else.

    With ``base`` the links to pages are full addresses, for a reader outside
    the site; without it they name the page's file, which Jekyll turns into
    the page's address.
    """
    names = {path: name for name, path, _, _ in PAGES}

    def target(match: re.Match[str]) -> str:
        link = match.group(2)
        if re.match(r"[a-z][a-z0-9+.-]*:|#|/", link):
            return match.group(0)
        path, _, fragment = link.partition("#")
        path = posixpath.normpath(posixpath.join(posixpath.dirname(source), path))
        fragment = f"#{fragment}" if fragment else ""
        if path in names:
            page = address(names[path], base) if base else f"{names[path]}.md"
            return f"{match.group(1)}{page}{fragment}{match.group(3)}"
        kind = "tree" if (root / path).is_dir() else "blob"
        return f"{match.group(1)}{REPOSITORY}/{kind}/main/{path}{fragment}{match.group(3)}"

    lines, fenced = [], False
    for line in text.splitlines():
        if _FENCE.match(line):
            fenced = not fenced
        lines.append(line if fenced else _LINK.sub(target, line))
    return "\n".join(lines) + "\n"


def version(root: Path) -> str:
    return re.search(r'"([^"]+)"', (root / "src" / "verifier_kit" / "_version.py").read_text()).group(1)


def build(root: Path, out: Path, base: str = URL) -> None:
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    menu = " · ".join(f"[{title}]({name}.md)" for name, _, title, _ in PAGES) + "\n\n"
    pages = []
    for name, source, title, _ in PAGES:
        text = (root / source).read_text()
        page = menu + relink(text, source, root, None)
        if "{{" in page or "{%" in page:
            page = "{% raw %}\n" + page + "{% endraw %}\n"
        # With a title of its own every page is built, whatever its file is called.
        (out / f"{name}.md").write_text(f"---\ntitle: {title}\n---\n\n{page}")
        pages.append(
            {"name": name, "title": title, "url": address(name, base), "text": relink(text, source, root, base)}
        )

    served = urlsplit(base)
    (out / "_config.yml").write_text(
        _CONFIG.format(summary=SUMMARY, origin=f"{served.scheme}://{served.netloc}", path=served.path.rstrip("/"))
    )
    (out / "docs.json").write_text(
        json.dumps({"name": "verifier-kit", "version": version(root), "url": base, "pages": pages}, indent=1) + "\n"
    )
    listed = {name: f"- [{title}]({address(name, base)}): {about}" for name, _, title, about in PAGES}
    (out / "llms.txt").write_text(
        f"# verifier-kit\n\n> {SUMMARY}\n\n"
        f"All pages in one file: {base}llms-full.txt. The documentation's MCP server: {base}mcp.py.\n\n"
        "## Docs\n\n" + "\n".join(listed[name] for name in MAIN) + "\n\n"
        "## Optional\n\n" + "\n".join(line for name, line in listed.items() if name not in MAIN) + "\n"
    )
    (out / "llms-full.txt").write_text(
        "\n\n".join(f"<!-- {page['title']}: {page['url']} -->\n\n{page['text'].strip()}" for page in pages) + "\n"
    )
    shutil.copyfile(root / "mcp" / "server.py", out / "mcp.py")


def main() -> None:
    parser = argparse.ArgumentParser(description="Build the documentation site's source into a folder.")
    parser.add_argument("out", type=Path, help="the folder to write; whatever it holds is replaced")
    parser.add_argument("--url", default=URL, help="the address the site is served at")
    options = parser.parse_args()
    build(Path(__file__).resolve().parent.parent, options.out, options.url.rstrip("/") + "/")


if __name__ == "__main__":
    main()
