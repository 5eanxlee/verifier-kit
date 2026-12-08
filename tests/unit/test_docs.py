"""The documentation site's source, and the MCP server that answers from it."""

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from verifier_kit import __version__

ROOT = Path(__file__).resolve().parents[2]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


site = load("kit_site", "tools/site.py")
server = load("kit_docs_server", "mcp/server.py")
LINK = re.compile(r"\]\(([^)\s]+)\)")


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    out = tmp_path_factory.mktemp("site")
    site.build(ROOT, out)
    return out


@pytest.fixture
def docs(built):
    return server.Docs(str(built / "docs.json"))


def ask(docs, method, **params):
    return server.handle(docs, {"jsonrpc": "2.0", "id": 7, "method": method, "params": params})


def call(docs, tool, **arguments):
    result = ask(docs, "tools/call", name=tool, arguments=arguments)["result"]
    return result["isError"], result["content"][0]["text"]


def test_the_site_holds_every_page_and_what_programs_read(built):
    names = [name for name, _, _, _ in site.PAGES]
    document = json.loads((built / "docs.json").read_text())
    assert [page["name"] for page in document["pages"]] == names and document["version"] == __version__
    assert all((built / f"{name}.md").read_text().startswith("---\ntitle: ") for name in names)
    assert "url: https://5eanxlee.github.io\nbaseurl: /verifier-kit\n" in (built / "_config.yml").read_text()
    assert (built / "mcp.py").read_bytes() == (ROOT / "mcp" / "server.py").read_bytes()
    listed = (built / "llms.txt").read_text()
    assert all(page["url"] in listed for page in document["pages"])
    assert all(page["text"].strip() in (built / "llms-full.txt").read_text() for page in document["pages"])


def test_links_lead_to_a_page_or_to_the_repository(built):
    for page in built.glob("*.md"):
        for target in LINK.findall(page.read_text()):
            if not re.match(r"[a-z]+:|#", target):
                assert (built / target.partition("#")[0]).is_file(), f"{page.name}: {target}"
    for page in json.loads((built / "docs.json").read_text())["pages"]:
        fenced = re.sub(r"```.*?```", "", page["text"], flags=re.S)
        assert [target for target in LINK.findall(fenced) if not re.match(r"https?:|mailto:|#", target)] == []


def test_every_link_to_a_section_finds_one(docs):
    """The anchors the server works out are the ones the documents' own links already use."""
    docs.load()
    anchors = {page.url: {section.anchor for section in page.sections} for page in docs.pages.values()}
    checked = 0
    for page in docs.pages.values():
        for target in LINK.findall("\n".join(page.lines)):
            address, _, anchor = target.partition("#")
            if anchor and (address or page.url) in anchors:
                assert anchor in anchors[address or page.url], f"{page.name}: {target}"
                checked += 1
    assert checked > 10


def test_the_handshake_names_the_server_and_its_tools(docs):
    hello = ask(docs, "initialize", protocolVersion="2025-06-18", capabilities={}, clientInfo={"name": "t"})["result"]
    assert hello["protocolVersion"] == "2025-06-18" and hello["serverInfo"]["name"] == "verifier-kit-docs"
    assert ask(docs, "initialize", protocolVersion="1999-01-01")["result"]["protocolVersion"] == server.PROTOCOLS[0]
    tools = ask(docs, "tools/list")["result"]["tools"]
    assert [tool["name"] for tool in tools] == ["search_verifier_kit_docs", "read_verifier_kit_docs"]
    assert ask(docs, "ping")["result"] == {}
    assert server.handle(docs, {"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert ask(docs, "resources/list")["error"]["code"] == -32601
    assert ask(docs, "tools/call", name="other", arguments={})["error"]["code"] == -32602


def test_a_name_is_found_where_it_is_defined(docs):
    failed, found = call(docs, "search_verifier_kit_docs", query="allow_symlinks", limit=3)
    first = found.split("\n1. ")[1].split("\n2. ")[0]
    assert not failed and first.startswith("Reference > Settings") and "| `allow_symlinks` |" in first
    assert 'page="reference", section="settings"' in first and "reference.html#settings" in first
    _, found = call(docs, "search_verifier_kit_docs", query="what changed in 2.0.0")
    assert found.split("\n1. ")[1].startswith("Changelog > 2.0.0")
    assert call(docs, "search_verifier_kit_docs", query="zzzqqq")[1].startswith("Nothing in the documentation")
    assert (
        call(docs, "search_verifier_kit_docs", query="   ")[0]
        and call(docs, "search_verifier_kit_docs", query="x", limit=0)[0]
    )


def test_reading_gives_the_outline_a_page_or_one_section(docs):
    failed, outline = call(docs, "read_verifier_kit_docs")
    assert not failed and "reference: Reference" in outline and "#settings: Settings" in outline
    failed, section = call(docs, "read_verifier_kit_docs", page="reference", section="settings")
    assert not failed and section.startswith("Reference > Settings\n") and "`on_deadline`" in section
    assert "## Files in a task" not in section
    assert call(docs, "read_verifier_kit_docs", page="reference#settings")[1] == section
    assert call(docs, "read_verifier_kit_docs", page="Reference.md", section="Settings")[1] == section
    failed, page = call(docs, "read_verifier_kit_docs", page="quickstart")
    assert not failed and page.startswith("Quick start\n") and "## 5. Check and run" in page
    assert call(docs, "read_verifier_kit_docs", page="nowhere")[0]
    assert call(docs, "read_verifier_kit_docs", page="reference", section="no such section")[0]
    assert call(docs, "read_verifier_kit_docs", section="settings")[0]


def test_pages_already_fetched_outlast_a_failed_refresh(docs, tmp_path):
    docs.load()
    docs.source, docs._fetched = str(tmp_path / "gone.json"), float("-inf")
    assert not call(docs, "read_verifier_kit_docs", page="concepts")[0]
    failed, said = call(server.Docs(str(tmp_path / "gone.json")), "read_verifier_kit_docs")
    assert failed and "could not be read" in said


def test_the_server_answers_over_its_standard_streams(built):
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "read_verifier_kit_docs"}},
    ]
    sent = "\n".join(map(json.dumps, lines)) + "\nnot json\n"
    done = subprocess.run(
        [sys.executable, str(ROOT / "mcp" / "server.py"), "--docs", str(built / "docs.json")],
        input=sent.encode(),
        capture_output=True,
        timeout=60,
    )
    replies = [json.loads(line) for line in done.stdout.splitlines()]
    assert done.returncode == 0 and [reply.get("id") for reply in replies] == [1, 2, None]
    assert "verifier-kit documentation" in replies[1]["result"]["content"][0]["text"]
    assert replies[2]["error"]["code"] == -32700
