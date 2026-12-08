"""Checks of a task folder against the kit's rules.

Each rule takes a task folder and returns its findings. ``verify check`` runs
them from the command line, and :mod:`verifier_kit.lint` offers the same rules to
``harbor lint``. A task without ``[metadata.verifier-kit]`` is not checked.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from verifier_kit import config, namespaces
from verifier_kit import task as tasks

__all__ = ["RULES", "Finding", "Rule", "run"]


@dataclass(frozen=True)
class Finding:
    rule: str
    message: str
    file: str | None = None
    line: int | None = None


@dataclass(frozen=True)
class Rule:
    name: str
    description: str
    function: Callable[[Path], list[Finding]]


_REWARD = re.compile(r"reward\.(?:txt|json)")
_WRITES = re.compile(r">\s*\S*reward\.|write_text|write_bytes|\.write\(|dump\(|\btee\b|open\([^)]*[\"'][wax]")
_PRIVILEGE = re.compile(
    r"\b(?:setpriv|runuser|gosu|su-exec|sudo)\b|\bos\.set(?:res|re|e)?[ug]id\b|chroot\s+--userspec"
    r"|\bsu\s+(?:-|[\w.-]+\s+(?:-[\w-]+(?:\s+[^-\s]\S*)?\s+)*-c\b)|[\"']/(?:[\w.-]+/)+su[\"']"
    r"|[\"']su[\"']\s*,\s*(?:[\"'][^\"']*[\"']\s*,\s*){0,3}[\"']-"
    r"|\b(?:Popen|subprocess\.\w+)\(.*\b(?:user|group)\s*=|\bextra_groups\s*="
)
_COMMENT = re.compile(r"^\s*(?:#|//|--|\*|/\*)")
_SCRIPT = (".py", ".sh", ".bash")
_KIT = re.compile(r"^\s*(?:from|import)\s+verifier_kit\b", re.M)


def _uses_kit(task: Path) -> bool:
    try:
        document = tomllib.loads((task / "task.toml").read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return False
    metadata = document.get("metadata", {})
    return isinstance(metadata.get(config.NAME), dict) or isinstance(metadata.get(config.EARLIER_NAME), dict)


def _scripts(task: Path) -> Iterator[tuple[str, list[str]]]:
    """The task's own scripts under tests/: what can run when the task is graded.

    A file counts by its suffix or by a first line that names an interpreter.
    Dockerfiles are left out, since their steps run when the image is built,
    and so is the kit's own folder.
    """
    tests = task / "tests"
    for path in sorted(tests.rglob("*")):
        relative = path.relative_to(task).as_posix()
        if relative.startswith("tests/verifier-kit/") or not path.is_file() or path.stat().st_size > 2 * 2**20:
            continue
        try:
            if not relative.endswith(_SCRIPT):
                with path.open("rb") as start:
                    if start.read(2) != b"#!":
                        continue
            yield relative, path.read_text().splitlines()
        except (OSError, UnicodeDecodeError):
            continue


def _code(lines: list[str]) -> str:
    return "\n".join(line for line in lines if not _COMMENT.match(line))


def _scan(
    task: Path, rule: str, pattern: re.Pattern[str], message: str, also: re.Pattern[str] | None = None
) -> list[Finding]:
    """One finding per line of the task's scripts that matches; comment lines are skipped."""
    return [
        Finding(rule, message.format(match=match.group(0)), relative, number)
        for relative, lines in _scripts(task)
        for number, line in enumerate(lines, 1)
        if not _COMMENT.match(line) and (match := pattern.search(line)) and (also is None or also.search(line))
    ]


def _leads_to(scripts: dict[str, list[str]], start: str, targets: set[str]) -> bool:
    """Whether ``start`` leads to one of the targets, through scripts that name or import the next."""
    by_name: dict[str, list[str]] = {}
    by_module: dict[str, list[str]] = {}
    for relative in scripts:
        by_name.setdefault(Path(relative).name, []).append(relative)
        if relative.endswith(".py"):
            by_module.setdefault(Path(relative).stem, []).append(relative)
    reached, waiting = {start}, [start]
    while waiting:
        text = _code(scripts.get(waiting.pop(), []))
        found = {script for word in re.findall(r"[\w.-]+", text) for script in by_name.get(word, ())}
        imports = re.findall(r"^\s*(?:from|import)\b.*$", text, re.M) + re.findall(r"\s-m\s+[\w.]+", text)
        found |= {script for line in imports for word in re.findall(r"\w+", line) for script in by_module.get(word, ())}
        if found & targets:
            return True
        waiting += found - reached
        reached |= found
    return False


def installed(task: Path) -> list[Finding]:
    name = "verifier-kit/installed"
    try:
        record = tasks.manifest(task)
    except tasks.TaskError as exc:
        return [Finding(name, str(exc), tasks.MANIFEST)]
    wheel = task / "tests" / "verifier-kit" / str(record.get("wheel"))
    found = sorted(path.name for path in (task / "tests" / "verifier-kit").glob("*.whl"))
    if found != [wheel.name]:
        return [
            Finding(
                name,
                f"tests/verifier-kit/ should hold exactly {wheel.name}, found {found or 'no wheel'}",
                tasks.MANIFEST,
            )
        ]
    if tasks.sha256(wheel) != record.get("sha256"):
        return [Finding(name, f"{wheel.name} does not match the hash in the manifest", tasks.MANIFEST)]
    release = tasks.own_wheel()
    if release is not None and release.name == wheel.name and tasks.sha256(release) != record.get("sha256"):
        return [Finding(name, f"{wheel.name} differs from the released wheel of that version", tasks.MANIFEST)]
    return []


def in_sync(task: Path) -> list[Finding]:
    name = "verifier-kit/in-sync"
    try:
        expected = tasks.expected(task)
    except (tasks.TaskError, config.ConfigError) as exc:
        return [Finding(name, str(exc), "task.toml")]
    findings = [
        Finding(name, "the generated part is out of date; run `verify sync`", relative)
        for relative, text in expected.items()
        if not (task / relative).exists() or (task / relative).read_text() != text
    ]
    if "tests/Dockerfile" not in expected:
        findings.append(Finding(name, "tests/Dockerfile has no install lines for the kit", "tests/Dockerfile"))
    return findings


def reward_written_by_kit(task: Path) -> list[Finding]:
    return _scan(
        task,
        "verifier-kit/reward-written-by-kit",
        _REWARD,
        "{match} is written by the kit's outcome module, not by the task",
        also=_WRITES,
    )


def no_privilege_code(task: Path) -> list[Finding]:
    return _scan(
        task,
        "verifier-kit/no-privilege-code",
        _PRIVILEGE,
        "{match}: run the submission through Worker, Session or Service, and a program of the grader's own that "
        "needs a system account through run_as",
    )


def separate_verifier(task: Path) -> list[Finding]:
    name = "verifier-kit/separate-verifier"
    verifier = tomllib.loads((task / "task.toml").read_text()).get("verifier", {})
    findings = []
    if verifier.get("environment_mode", "separate" if "environment" in verifier else "shared") != "separate":
        findings.append(Finding(name, '[verifier] must set environment_mode = "separate"', "task.toml"))
    if verifier.get("user", "root") not in ("root", 0, "0"):
        findings.append(Finding(name, "[verifier].user must be root, so that the boundary can be set up", "task.toml"))
    return findings


def isolation(task: Path) -> list[Finding]:
    name = "verifier-kit/isolation"
    compose = task / tasks.COMPOSE
    text = compose.read_text() if compose.is_file() else ""
    if config.from_task(task).isolation != "namespaces":
        if text.startswith(namespaces.MARK):
            return [
                Finding(
                    name, 'it was generated for isolation = "namespaces", which is not set; remove it', tasks.COMPOSE
                )
            ]
        return []
    said = "\n".join(line.split("#", 1)[0] for line in text.splitlines())
    if re.search(r"privileged:\s*true", said) or all(word in said for word in namespaces.NEEDS):
        return []
    needs = ", ".join(namespaces.NEEDS)
    return [Finding(name, f"it must give the verifier's main service {needs}; run `verify sync`", tasks.COMPOSE)]


def entry_point(task: Path) -> list[Finding]:
    name = "verifier-kit/entry-point"
    if not (task / "tests" / "test.sh").is_file():
        return [Finding(name, "tests/test.sh is missing", "tests/test.sh")]
    scripts = dict(_scripts(task))
    graders = sorted(
        relative
        for relative, lines in scripts.items()
        if _KIT.search(_code(lines)) and re.search(r"\bgrade\(", _code(lines))
    )
    if not graders:
        return [Finding(name, "no file under tests/ passes a grader function to verifier_kit.grade()", "tests/test.sh")]
    if not _leads_to(scripts, "tests/test.sh", set(graders)):
        return [
            Finding(
                name,
                f"tests/test.sh does not run {' or '.join(graders)}, which calls verifier_kit.grade(); have it run that "
                "file, or delete it and run `verify init` for the kit's own",
                "tests/test.sh",
            )
        ]
    return []


RULES = (
    Rule("verifier-kit/installed", "The task carries exactly one kit wheel, matching its manifest.", installed),
    Rule("verifier-kit/in-sync", "The generated parts match the task's [metadata.verifier-kit] settings.", in_sync),
    Rule("verifier-kit/reward-written-by-kit", "Only the kit writes the reward files.", reward_written_by_kit),
    Rule(
        "verifier-kit/no-privilege-code", "The task carries no privilege-dropping code of its own.", no_privilege_code
    ),
    Rule("verifier-kit/separate-verifier", "The verifier runs as root in its own container.", separate_verifier),
    Rule("verifier-kit/entry-point", "tests/test.sh runs the file that calls verifier_kit.grade().", entry_point),
    Rule(
        "verifier-kit/isolation",
        'With isolation = "namespaces", the verifier is given the privileges that namespaces need.',
        isolation,
    ),
)


def run(task: Path) -> list[Finding]:
    """Every finding for one task folder; none for a task that does not use the kit."""
    task = Path(task)
    if not _uses_kit(task):
        return []
    try:
        config.from_task(task)
    except config.ConfigError as exc:
        return [Finding("verifier-kit/in-sync", str(exc), "task.toml")]
    findings: list[Finding] = []
    for rule in RULES:
        findings.extend(rule.function(task))
    return findings
