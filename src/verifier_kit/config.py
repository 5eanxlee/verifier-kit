"""A task's settings for the kit.

A task declares them in ``task.toml`` under ``[metadata.verifier-kit]``. ``verify sync``
copies them to ``tests/verifier-kit.json``, which is what the grader reads.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from verifier_kit._version import __version__
from verifier_kit.errors import Fault

__all__ = ["ARTIFACTS_DIR", "CAPTURE_DIR", "Config", "Snapshot", "from_mapping", "from_task", "load"]

NAME = "verifier-kit"
# The kit was called Vision before 2.0.0; tasks and captures from then are still recognised.
EARLIER_NAME = "vision"
ARTIFACTS_DIR = "/logs/artifacts"
CAPTURE_DIR = f"{ARTIFACTS_DIR}/{NAME}"
EARLIER_CAPTURE_DIR = f"{ARTIFACTS_DIR}/{EARLIER_NAME}"
GRADER_CONFIG = "/tests/verifier-kit.json"

_PATTERN = re.compile(r"[A-Za-z0-9._/*?\[\]{}!@+,=~^-]+")
_COMMIT = re.compile(r"[0-9a-f]{7,64}")
_USER = re.compile(r"[A-Za-z0-9._-]+")
_KEYS = {
    "version",
    "scale",
    "deadline_sec",
    "on_deadline",
    "intake",
    "root",
    "baseline",
    "graded",
    "ignored",
    "exclude",
    "allow_symlinks",
    "max_bytes",
    "max_files",
    "agent_user",
    "stop",
    "isolation",
    "collect_timeout_sec",
    "private_paths",
    "snapshot",
}


class ConfigError(Fault, ValueError):
    """The task's settings for the kit are missing or invalid."""


@dataclass(frozen=True)
class Snapshot:
    """A file a side service writes after the agent has finished."""

    service: str
    command: str
    path: str
    user: str | None = None
    timeout_sec: float = 120.0


@dataclass(frozen=True)
class Config:
    version: str = __version__
    scale: str = "binary"
    deadline_sec: float | None = None
    on_deadline: str = "zero"
    intake: str = "none"
    root: str = ""
    baseline: str = ""
    graded: tuple[str, ...] = ()
    ignored: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    allow_symlinks: bool = True
    max_bytes: int = 0
    max_files: int = 20_000
    agent_user: str = "root"
    stop: str = ""
    isolation: str = "users"
    collect_timeout_sec: float = 300.0
    private_paths: tuple[str, ...] = ("/tests", "/logs/verifier")
    snapshot: tuple[Snapshot, ...] = field(default_factory=tuple)

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2) + "\n"


# Seconds of the verifier's own time limit kept back for closing the sessions and writing the outcome.
_DEADLINE_RESERVE = 60.0
# Harbor's time limit for a verifier that sets none.
_VERIFIER_TIMEOUT = 600.0


def from_mapping(
    table: Mapping[str, Any], *, agent_user: str | None = None, verifier_timeout: float | None = None
) -> Config:
    """Validate a ``[metadata.verifier-kit]`` table and fill in its defaults.

    ``verifier_timeout`` is the task's ``[verifier].timeout_sec``. A task that
    sets no ``deadline_sec`` gets one a little below it, so that the grader
    writes an outcome before Harbor stops the verifier.
    """
    unknown = sorted(set(table) - _KEYS)
    if unknown:
        raise ConfigError(f"unknown [metadata.verifier-kit] keys: {', '.join(unknown)}")
    values: dict[str, Any] = dict(table)
    values["graded"] = tuple(_patterns(values.get("graded", ()), "graded"))
    values["ignored"] = tuple(_patterns(values.get("ignored", ()), "ignored"))
    values["exclude"] = tuple(_patterns(values.get("exclude", ()), "exclude"))
    values["private_paths"] = tuple(values.get("private_paths", Config.private_paths))
    values["snapshot"] = tuple(
        item if isinstance(item, Snapshot) else Snapshot(**item) for item in values.get("snapshot", ())
    )
    values.setdefault("agent_user", agent_user or "root")
    if values.get("deadline_sec") is None and verifier_timeout is not None:
        values["deadline_sec"] = max(verifier_timeout - _DEADLINE_RESERVE, verifier_timeout / 2)
    config = Config(**values)

    if config.scale not in ("binary", "continuous"):
        raise ConfigError(f"scale must be 'binary' or 'continuous', got {config.scale!r}")
    if config.on_deadline not in ("zero", "error"):
        raise ConfigError(f"on_deadline must be 'zero' or 'error', got {config.on_deadline!r}")
    if config.intake not in ("patch", "files", "file", "none"):
        raise ConfigError(f"intake must be 'patch', 'files', 'file' or 'none', got {config.intake!r}")
    if config.isolation not in ("users", "namespaces"):
        raise ConfigError(f"isolation must be 'users' or 'namespaces', got {config.isolation!r}")
    if not isinstance(config.allow_symlinks, bool):
        raise ConfigError(f"allow_symlinks must be true or false, got {config.allow_symlinks!r}")
    if not config.allow_symlinks and config.intake == "none":
        raise ConfigError("allow_symlinks = false applies to a task with an intake")
    if not _USER.fullmatch(str(config.agent_user)):
        raise ConfigError(f"agent_user is not a plain user name: {config.agent_user!r}")
    stop = config.stop or ("none" if config.agent_user in ("root", "0") else "user")
    if stop not in ("user", "all", "none"):
        raise ConfigError(f"stop must be 'user', 'all' or 'none', got {stop!r}")
    if stop == "user" and config.agent_user in ("root", "0"):
        raise ConfigError("stop = 'user' needs an agent that does not run as root")
    max_bytes = config.max_bytes
    if config.intake != "none":
        if not config.root.startswith("/") or ".." in Path(config.root).parts or config.root == "/":
            raise ConfigError(f"root must be an absolute path below /, got {config.root!r}")
        if not _PATTERN.fullmatch(config.root):
            raise ConfigError(f"root has characters the collect step cannot quote: {config.root!r}")
        if config.intake == "file":
            if config.graded or config.ignored or config.exclude:
                raise ConfigError(
                    "intake = 'file' grades the one file at root; graded, ignored and exclude do not apply"
                )
        elif not config.graded:
            raise ConfigError("graded must list at least one path pattern")
        if any("/" in name for name in config.exclude):
            raise ConfigError("exclude holds file or folder names, without slashes")
        if config.exclude and config.intake != "files":
            raise ConfigError("exclude applies to intake = 'files' only")
        max_bytes = max_bytes or (64 * 2**20 if config.intake == "patch" else 2**30)
    if config.intake == "patch" and not _COMMIT.fullmatch(config.baseline):
        raise ConfigError(f"baseline must be a commit id in lower-case hex, got {config.baseline!r}")
    for path in config.private_paths:
        if not str(path).startswith("/") or len(Path(path).parts) < 2:
            raise ConfigError(f"private_paths are absolute directories below /, got {path!r}")
    for item in config.snapshot:
        if not item.path.startswith("/") or not item.service or not item.command:
            raise ConfigError("each snapshot needs a service, a command and an absolute path")
    return Config(**{**asdict(config), "stop": stop, "max_bytes": max_bytes, "snapshot": config.snapshot})


def _patterns(value: Any, name: str) -> list[str]:
    if isinstance(value, str):
        raise ConfigError(f"{name} is a list of path patterns")
    patterns = []
    for pattern in value:
        if not isinstance(pattern, str) or not _PATTERN.fullmatch(pattern):
            raise ConfigError(f"{name} pattern has unsupported characters: {pattern!r}")
        if pattern.startswith("/") or ".." in pattern.split("/"):
            raise ConfigError(f"{name} patterns are relative to root: {pattern!r}")
        patterns.append(pattern)
    return patterns


def from_task(task: Path) -> Config:
    """Read the settings from a task folder's ``task.toml``."""
    try:
        document = tomllib.loads((Path(task) / "task.toml").read_text())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"cannot read {Path(task) / 'task.toml'}: {exc}") from exc
    table = document.get("metadata", {}).get(NAME)
    if not isinstance(table, dict):
        if isinstance(document.get("metadata", {}).get(EARLIER_NAME), dict):
            raise ConfigError(
                f"{Path(task) / 'task.toml'} has [metadata.{EARLIER_NAME}], the kit's earlier name; "
                "run `verify update` on the task"
            )
        raise ConfigError(f"{Path(task) / 'task.toml'} has no [metadata.verifier-kit] table")
    agent_user = document.get("agent", {}).get("user")
    timeout = document.get("verifier", {}).get("timeout_sec", _VERIFIER_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ConfigError(f"[verifier].timeout_sec must be a positive number, got {timeout!r}")
    return from_mapping(
        table, agent_user=str(agent_user) if agent_user is not None else None, verifier_timeout=float(timeout)
    )


def load(path: str | Path | None = None, *, required: bool = True) -> Config:
    """Read the settings inside the grader, from ``tests/verifier-kit.json``."""
    source = Path(path or os.environ.get("VERIFIER_KIT_CONFIG", GRADER_CONFIG))
    try:
        table = json.loads(source.read_text())
    except FileNotFoundError:
        if required:
            raise ConfigError(f"{source} is missing; run `verify sync` on the task") from None
        return Config()
    except (OSError, ValueError) as exc:
        raise ConfigError(f"cannot read {source}: {exc}") from exc
    return from_mapping(table)
