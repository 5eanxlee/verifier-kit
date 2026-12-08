#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""An MCP server for verifier-kit's documentation.

It speaks the Model Context Protocol over standard input and output and gives
an assistant two tools: one searches the documentation, the other reads a page
or one section of it. The pages are fetched from the published site, so the
answers follow the current documentation without a reinstall.

    uv run https://5eanxlee.github.io/verifier-kit/mcp.py

It needs Python 3.10 or later and nothing else. ``--docs``, or the variable
``VERIFIER_KIT_DOCS``, names another copy of ``docs.json``: a URL or a file.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.request
from collections import Counter
from dataclasses import dataclass
from typing import IO, Any

NAME = "verifier-kit-docs"
VERSION = "1.0.0"
SOURCE = "https://5eanxlee.github.io/verifier-kit/docs.json"
# The protocol revisions this server answers, newest first.
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

_REFRESH_SECONDS = 3600
_FETCH_SECONDS = 20
_SOURCE_BYTES = 16 * 2**20
_PAGE_CHARACTERS = 60_000
_SNIPPET_CHARACTERS = 320
_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$")
_FENCE = re.compile(r"^[ \t]*(```|~~~)")
# A release number such as 2.1.0 stays one word.
_WORD = re.compile(r"[a-z0-9_]+(?:\.[0-9]+)*")
_COMMON = frozenset(
    "a an and are as at be by can do does for from how i in is it of on or that the this to what when where which "
    "why with".split()
)

_RELEASE = re.compile(r"[0-9]+(?:\.[0-9]+)+")
# The reference answers a question before the record of changes does.
_WEIGHT = {"changelog": 0.5, "contributing": 0.8}

INSTRUCTIONS = (
    "The documentation of verifier-kit, a grading kit for agent tasks that run on Harbor: its settings, the `verify` "
    "command, the grader's Python interface, and how a run is collected, graded and scored. Search first, then read "
    "the section a result names. Prefer what these pages say over prior knowledge of the kit."
)

TOOLS = [
    {
        "name": "search_verifier_kit_docs",
        "title": "Search the verifier-kit documentation",
        "description": (
            "Search verifier-kit's documentation and return the sections that match best, each with its address, "
            "a short excerpt and the page and section to pass to read_verifier_kit_docs. Use it for any question "
            "about the kit: a setting in [metadata.verifier-kit], the `verify` command, grade() and outcome, "
            "sessions and workers, intake of a patch or of files, the collect step, or what changed in a release."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Words to look for, or a setting or function name."},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 20,
                    "description": "Results wanted; 6 by default.",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
    {
        "name": "read_verifier_kit_docs",
        "title": "Read the verifier-kit documentation",
        "description": (
            "Read verifier-kit's documentation as Markdown. With no arguments it lists the pages and their "
            "sections. With `page` it returns that page; with `page` and `section` it returns that section and "
            "the sections below it, which is the cheaper way to read a long page such as the reference."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "page": {"type": "string", "description": "A page's name, such as `reference` or `concepts`."},
                "section": {"type": "string", "description": "A section of the page, by its anchor or its heading."},
            },
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "idempotentHint": True},
    },
]


class Unavailable(Exception):
    """The documentation could not be fetched or read."""


class Refused(Exception):
    """The arguments of a tool call do not name anything in the documentation."""


@dataclass(frozen=True)
class Section:
    page: str
    path: tuple[str, ...]
    anchor: str
    level: int
    start: int
    own_end: int
    end: int


@dataclass(frozen=True)
class Page:
    name: str
    title: str
    url: str
    lines: tuple[str, ...]
    sections: tuple[Section, ...]


def anchor_of(heading: str, taken: Counter[str]) -> str:
    """The anchor GitHub and the site give a heading; a repeated one is numbered."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading)
    slug = re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-")
    taken[slug] += 1
    return slug if taken[slug] == 1 else f"{slug}-{taken[slug] - 1}"


def plain(heading: str) -> str:
    """A heading without its Markdown marks."""
    return re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading).replace("`", "").strip()


def parse(name: str, title: str, url: str, text: str) -> Page:
    """Split one page into sections at its headings, leaving fenced code alone."""
    lines = tuple(text.splitlines())
    found: list[tuple[int, int, str]] = []
    fenced = False
    for number, line in enumerate(lines):
        if _FENCE.match(line):
            fenced = not fenced
        elif not fenced and (match := _HEADING.match(line)):
            found.append((number, len(match.group(1)), match.group(2)))
    taken: Counter[str] = Counter()
    sections = []
    trail: list[tuple[int, str]] = []
    for index, (start, level, heading) in enumerate(found):
        while trail and trail[-1][0] >= level:
            trail.pop()
        trail.append((level, plain(heading)))
        own_end = found[index + 1][0] if index + 1 < len(found) else len(lines)
        end = next((later for later, depth, _ in found[index + 1 :] if depth <= level), len(lines))
        # The page's own top heading is its title; the trail below it names the section.
        path = (title, *(text for depth, text in trail if depth > 1))
        sections.append(Section(name, path, anchor_of(heading, taken), level, start, own_end, end))
    return Page(name, title, url, lines, tuple(sections))


def words(text: str) -> list[str]:
    """The words of a text, with the parts of names such as ``deadline_sec`` beside the names."""
    found = []
    for word in _WORD.findall(text.lower()):
        found.append(word)
        if "_" in word:
            found.extend(part for part in word.split("_") if part)
    return found


def _defining(asked: list[str]) -> re.Pattern[str]:
    """Matches a line that introduces one of the words: a table row, a list entry or a heading that starts with it in code."""
    names = "|".join(re.escape(word) for word in asked)
    return re.compile(rf"^[ \t]*(?:\|[ \t]*|[-*][ \t]+|#+[ \t]+)?(?:\*\*)?`(?:[\w.]+\.)?(?:{names})\b", re.I)


class Docs:
    """The documentation, fetched when first needed and again when it has grown old."""

    def __init__(self, source: str) -> None:
        self.source = source
        self.pages: dict[str, Page] = {}
        self.version = ""
        self._fetched = 0.0
        self._index: list[tuple[Section, Counter[str], int]] = []
        self._spread: Counter[str] = Counter()

    def load(self) -> None:
        if self.pages and time.monotonic() - self._fetched < _REFRESH_SECONDS:
            return
        try:
            self._build(json.loads(self._fetch()))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if not self.pages:
                raise Unavailable(f"the documentation at {self.source} could not be read: {exc}") from exc
            print(f"{NAME}: keeping the pages already fetched: {exc}", file=sys.stderr)
        self._fetched = time.monotonic()

    def _fetch(self) -> bytes:
        if re.match(r"https?://", self.source):
            request = urllib.request.Request(self.source, headers={"User-Agent": f"{NAME}/{VERSION}"})
            with urllib.request.urlopen(request, timeout=_FETCH_SECONDS) as reply:
                return reply.read(_SOURCE_BYTES)
        with open(os.path.expanduser(self.source), "rb") as file:
            return file.read(_SOURCE_BYTES)

    def _build(self, document: dict[str, Any]) -> None:
        pages = {}
        for item in document["pages"]:
            pages[item["name"]] = parse(item["name"], item["title"], item["url"], item["text"])
        if not pages:
            raise ValueError("it lists no pages")
        index, spread = [], Counter()
        for page in pages.values():
            for section in page.sections:
                body = " ".join(page.lines[section.start : section.own_end])
                counts = Counter(words(body))
                index.append((section, counts, sum(counts.values())))
                spread.update(counts.keys())
        self.pages, self.version = pages, str(document.get("version", ""))
        self._index, self._spread = index, spread

    def search(self, query: str, limit: int) -> list[tuple[Section, str]]:
        """The sections that match a query best, each with the lines that show why."""
        self.load()
        asked = [word for word in dict.fromkeys(words(query)) if word not in _COMMON] or list(
            dict.fromkeys(words(query))
        )
        if not asked:
            raise Refused("the query holds no words to look for")
        mean = sum(length for _, _, length in self._index) / max(len(self._index), 1)
        phrase = " ".join(query.lower().split())
        defines = _defining(asked)
        # A question that names a release is a question about the record of changes.
        weight = {"changelog": 2.0} if any(_RELEASE.fullmatch(word) for word in asked) else _WEIGHT
        ranked = []
        for section, counts, length in self._index:
            score = 0.0
            for word in asked:
                if counts[word]:
                    rarity = math.log(1 + (len(self._index) - self._spread[word] + 0.5) / (self._spread[word] + 0.5))
                    score += rarity * counts[word] * 2.2 / (counts[word] + 1.2 * (0.25 + 0.75 * length / mean))
            if not score:
                continue
            heading = set(words(" ".join(section.path[1:])))
            score *= 1 + 1.5 * sum(word in heading for word in asked) / len(asked)
            lines = self.pages[section.page].lines[section.start : section.own_end]
            if len(phrase) > 3 and any(phrase in line.lower() for line in lines):
                score *= 1.5
            # The row or entry that introduces a name outweighs the places that mention it.
            if any(defines.match(line) for line in lines):
                score *= 3
            ranked.append((score * weight.get(section.page, 1.0), section))
        ranked.sort(key=lambda item: -item[0])
        return [(section, self._excerpt(section, asked, defines)) for _, section in ranked[:limit]]

    def _excerpt(self, section: Section, asked: list[str], defines: re.Pattern[str]) -> str:
        lines = self.pages[section.page].lines[section.start + 1 : section.own_end]
        scored = [
            (bool(defines.match(line)), len(set(asked) & set(words(line))), -number, line.strip())
            for number, line in enumerate(lines)
        ]
        best = [line for _, hits, _, line in sorted(scored, reverse=True)[:2] if hits and line]
        if not best:
            best = [line.strip() for line in lines if line.strip()][:1]
        return "\n".join(line if len(line) <= _SNIPPET_CHARACTERS else self._around(line, asked) for line in best)

    @staticmethod
    def _around(line: str, asked: list[str]) -> str:
        """A long line, such as a table row, cut down to the part that holds the first word asked for."""
        low = line.lower()
        at = min((low.find(word) for word in asked if word in low), default=0)
        start = max(0, at - _SNIPPET_CHARACTERS // 4)
        cut = line[start : start + _SNIPPET_CHARACTERS]
        return ("... " if start else "") + cut + (" ..." if start + _SNIPPET_CHARACTERS < len(line) else "")

    def page(self, name: str) -> Page:
        self.load()
        wanted = name.strip().lower().removesuffix(".md").removesuffix(".html").rsplit("/", 1)[-1]
        wanted = {"readme": "index", "": "index"}.get(wanted, wanted)
        for page in self.pages.values():
            if wanted in (page.name, page.title.lower()):
                return page
        raise Refused(f"there is no page named {name!r}; the pages are: {', '.join(self.pages)}")

    def section(self, page: Page, name: str) -> Section:
        wanted = name.strip().lstrip("#").lower()
        for section in page.sections:
            if wanted in (section.anchor, section.path[-1].lower()):
                return section
        close = [section for section in page.sections if wanted in section.path[-1].lower() or wanted in section.anchor]
        if len(close) == 1:
            return close[0]
        listed = ", ".join(section.anchor for section in (close or page.sections)[:40])
        raise Refused(f"the page {page.name!r} has no single section matching {name!r}; its sections include: {listed}")


def outline(docs: Docs) -> str:
    docs.load()
    parts = [f"verifier-kit documentation{f', version {docs.version}' if docs.version else ''}", ""]
    for page in docs.pages.values():
        parts.append(f"{page.name}: {page.title} ({page.url})")
        for section in page.sections:
            if 2 <= section.level <= 3:
                parts.append(f"{'  ' * (section.level - 1)}#{section.anchor}: {section.path[-1]}")
        parts.append("")
    parts.append('Read one with page="<name>" and, for a single section, section="<anchor>".')
    return "\n".join(parts)


def search(docs: Docs, arguments: dict[str, Any]) -> str:
    query, limit = arguments.get("query"), arguments.get("limit", 6)
    if not isinstance(query, str) or not query.strip():
        raise Refused("query must be a text to look for")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 20:
        raise Refused("limit must be a whole number from 1 to 20")
    found = docs.search(query, limit)
    if not found:
        return f"Nothing in the documentation matches {query!r}. Call read_verifier_kit_docs without arguments for the list of pages and sections."
    parts = [f"{len(found)} section{'s' if len(found) != 1 else ''} for {query!r}:", ""]
    for number, (section, excerpt) in enumerate(found, 1):
        page = docs.pages[section.page]
        parts += [
            f"{number}. {' > '.join(section.path)}",
            f"   {page.url}#{section.anchor}",
            f'   read with: page="{section.page}", section="{section.anchor}"',
            *(f"   {line}" for line in excerpt.splitlines()),
            "",
        ]
    return "\n".join(parts).rstrip()


def read(docs: Docs, arguments: dict[str, Any]) -> str:
    name, wanted = arguments.get("page"), arguments.get("section")
    if any(value is not None and not isinstance(value, str) for value in (name, wanted)):
        raise Refused("page and section are texts")
    if not name:
        if wanted:
            raise Refused("section needs the page it belongs to")
        return outline(docs)
    if "#" in name and not wanted:
        name, wanted = name.split("#", 1)
    page = docs.page(name)
    if wanted:
        section = docs.section(page, wanted)
        text = "\n".join(page.lines[section.start : section.end]).strip()
        return f"{' > '.join(section.path)}\n{page.url}#{section.anchor}\n\n{text}"
    text = "\n".join(page.lines).strip()
    if len(text) > _PAGE_CHARACTERS:
        listed = ", ".join(section.anchor for section in page.sections if section.level == 2)
        text = text[:_PAGE_CHARACTERS] + f"\n\n[The page goes on. Read the rest by section: {listed}]"
    return f"{page.title}\n{page.url}\n\n{text}"


def handle(docs: Docs, message: Any) -> dict[str, Any] | None:
    """Answer one JSON-RPC message. A notification gets no answer."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, -32600, "not a JSON-RPC 2.0 message")
    method, identity = message.get("method"), message.get("id")
    if not isinstance(method, str) or "id" not in message:
        return None
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    if method == "initialize":
        asked = params.get("protocolVersion")
        return _result(
            identity,
            {
                "protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": NAME, "title": "verifier-kit documentation", "version": VERSION},
                "instructions": INSTRUCTIONS,
            },
        )
    if method == "ping":
        return _result(identity, {})
    if method == "tools/list":
        return _result(identity, {"tools": TOOLS})
    if method == "tools/call":
        tool = {"search_verifier_kit_docs": search, "read_verifier_kit_docs": read}.get(params.get("name"))
        if tool is None:
            return _error(identity, -32602, f"unknown tool: {params.get('name')!r}")
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            return _result(identity, {"content": [{"type": "text", "text": tool(docs, arguments)}], "isError": False})
        except (Refused, Unavailable) as exc:
            return _result(identity, {"content": [{"type": "text", "text": str(exc)}], "isError": True})
    return _error(identity, -32601, f"method not found: {method}")


def _result(identity: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": identity, "result": result}


def _error(identity: Any, code: int, text: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": identity, "error": {"code": code, "message": text}}


def serve(docs: Docs, incoming: IO[bytes], outgoing: IO[bytes]) -> None:
    """Answer messages, one JSON document a line, until the input ends."""
    for line in incoming:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            answer: Any = _error(None, -32700, "the message is not JSON")
        else:
            if isinstance(message, list):
                answer = [reply for reply in (handle(docs, item) for item in message) if reply is not None] or None
            else:
                answer = handle(docs, message)
        if answer is not None:
            outgoing.write(json.dumps(answer, ensure_ascii=False).encode() + b"\n")
            outgoing.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog=NAME, description="An MCP server for verifier-kit's documentation.")
    parser.add_argument(
        "--docs", default=os.environ.get("VERIFIER_KIT_DOCS") or SOURCE, help="docs.json: a URL or a file"
    )
    parser.add_argument("--version", action="version", version=f"{NAME} {VERSION}")
    options = parser.parse_args(argv)
    try:
        serve(Docs(options.docs), sys.stdin.buffer, sys.stdout.buffer)
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
