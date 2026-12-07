"""Checks of a task folder against the kit's rules.

Each rule takes a task folder and returns its findings. ``vision check`` runs
them from the command line, and :mod:`vision.lint` offers the same rules to
``harbor lint``. A task without ``[metadata.vision]`` is not checked.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from vision import config
from vision import task as tasks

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
    r"\b(?:setpriv|runuser|gosu|su-exec|sudo)\b|\bos\.set(?:res|re|e)?[ug]id\b|chroot\s+--userspec|\bsu\s+-"
    r"|\b(?:Popen|subprocess\.\w+)\(.*\b(?:user|group)\s*=|\bextra_groups\s*="
)
_COMMENT = re.compile(r"^\s*(?:#|//|--|\*|/\*)")


def _uses_kit(task: Path) -> bool:
    try:
        document = tomllib.loads((task / "task.toml").read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return False
    return isinstance(document.get("metadata", {}).get("vision"), dict)


def _own_text_files(task: Path) -> Iterator[tuple[str, list[str]]]:
    """The task's own text files under tests/, leaving out the kit's folder."""
    tests = task / "tests"
    for path in sorted(tests.rglob("*")):
        relative = path.relative_to(task).as_posix()
        if not path.is_file() or relative.startswith("tests/vision/") or relative == "tests/vision.json":
            continue
        if path.stat().st_size > 2 * 2**20:
            continue
        try:
            yield relative, path.read_text().splitlines()
        except UnicodeDecodeError:
            continue


def _scan(
    task: Path, rule: str, pattern: re.Pattern[str], message: str, also: re.Pattern[str] | None = None
) -> list[Finding]:
    """One finding per line of the task's own code that matches; comment lines are skipped."""
    return [
        Finding(rule, message.format(match=match.group(0)), relative, number)
        for relative, lines in _own_text_files(task)
        for number, line in enumerate(lines, 1)
        if not _COMMENT.match(line) and (match := pattern.search(line)) and (also is None or also.search(line))
    ]


def installed(task: Path) -> list[Finding]:
    name = "vision/installed"
    try:
        record = tasks.manifest(task)
    except tasks.TaskError as exc:
        return [Finding(name, str(exc), tasks.MANIFEST)]
    wheel = task / "tests" / "vision" / str(record.get("wheel"))
    found = sorted(path.name for path in (task / "tests" / "vision").glob("*.whl"))
    if found != [wheel.name]:
        return [
            Finding(
                name, f"tests/vision/ should hold exactly {wheel.name}, found {found or 'no wheel'}", tasks.MANIFEST
            )
        ]
    if tasks.sha256(wheel) != record.get("sha256"):
        return [Finding(name, f"{wheel.name} does not match the hash in the manifest", tasks.MANIFEST)]
    release = tasks.own_wheel()
    if release is not None and release.name == wheel.name and tasks.sha256(release) != record.get("sha256"):
        return [Finding(name, f"{wheel.name} differs from the released wheel of that version", tasks.MANIFEST)]
    return []


def in_sync(task: Path) -> list[Finding]:
    name = "vision/in-sync"
    try:
        expected = tasks.expected(task)
    except (tasks.TaskError, config.ConfigError) as exc:
        return [Finding(name, str(exc), "task.toml")]
    findings = [
        Finding(name, "the generated part is out of date; run `vision sync`", relative)
        for relative, text in expected.items()
        if not (task / relative).exists() or (task / relative).read_text() != text
    ]
    if "tests/Dockerfile" not in expected:
        findings.append(Finding(name, "tests/Dockerfile has no Vision install lines", "tests/Dockerfile"))
    return findings


def reward_written_by_kit(task: Path) -> list[Finding]:
    return _scan(
        task,
        "vision/reward-written-by-kit",
        _REWARD,
        "{match} is written by Vision's outcome module, not by the task",
        also=_WRITES,
    )


def no_privilege_code(task: Path) -> list[Finding]:
    return _scan(
        task,
        "vision/no-privilege-code",
        _PRIVILEGE,
        "{match}: run the submission through Worker, Session or Service instead",
    )


def separate_verifier(task: Path) -> list[Finding]:
    name = "vision/separate-verifier"
    verifier = tomllib.loads((task / "task.toml").read_text()).get("verifier", {})
    findings = []
    if verifier.get("environment_mode", "separate" if "environment" in verifier else "shared") != "separate":
        findings.append(Finding(name, '[verifier] must set environment_mode = "separate"', "task.toml"))
    if verifier.get("user", "root") not in ("root", 0, "0"):
        findings.append(Finding(name, "[verifier].user must be root, so that the boundary can be set up", "task.toml"))
    return findings


def entry_point(task: Path) -> list[Finding]:
    name = "vision/entry-point"
    if not (task / "tests" / "test.sh").is_file():
        return [Finding(name, "tests/test.sh is missing", "tests/test.sh")]
    for _, lines in _own_text_files(task):
        text = "\n".join(lines)
        if re.search(r"^\s*(?:from|import)\s+vision\b", text, re.M) and re.search(r"\bgrade\(", text):
            return []
    return [Finding(name, "no file under tests/ passes a grader function to vision.grade()", "tests/test.sh")]


RULES = (
    Rule("vision/installed", "The task carries exactly one kit wheel, matching its manifest.", installed),
    Rule("vision/in-sync", "The generated parts match the task's [metadata.vision] settings.", in_sync),
    Rule("vision/reward-written-by-kit", "Only Vision writes the reward files.", reward_written_by_kit),
    Rule("vision/no-privilege-code", "The task carries no privilege-dropping code of its own.", no_privilege_code),
    Rule("vision/separate-verifier", "The verifier runs as root in its own container.", separate_verifier),
    Rule("vision/entry-point", "The grader runs through vision.grade().", entry_point),
)


def run(task: Path) -> list[Finding]:
    """Every finding for one task folder; none for a task that does not use the kit."""
    task = Path(task)
    if not _uses_kit(task):
        return []
    findings: list[Finding] = []
    for rule in RULES:
        findings.extend(rule.function(task))
    return findings
