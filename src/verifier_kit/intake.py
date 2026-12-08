"""Taking in the agent's work inside the grader.

The collect step captured the work in the agent's container and Harbor copied
it over. This module checks that record and turns it into something to grade:

* :func:`apply` puts a captured change onto the grader's clean copy of the
  repository and returns the folder;
* :func:`files` unpacks the files the agent delivered and returns them;
* :func:`snapshot` returns a file a side service wrote.

Only the graded paths count. Anything else the agent changed is put back as it
was and listed in the details; it is never scored.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from verifier_kit import files as safe
from verifier_kit import outcome
from verifier_kit.config import CAPTURE_DIR, EARLIER_CAPTURE_DIR, Config, load
from verifier_kit.errors import Fail, Fault

__all__ = ["Delivered", "apply", "apply_patch", "files", "restore", "snapshot"]

_LISTED = 200
_GIT_ENV = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME": "/nonexistent",
    "LANG": "C.UTF-8",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_CONFIG_COUNT": "3",
    "GIT_CONFIG_KEY_0": "safe.directory",
    "GIT_CONFIG_VALUE_0": "*",
    "GIT_CONFIG_KEY_1": "core.hooksPath",
    "GIT_CONFIG_VALUE_1": "/dev/null",
    "GIT_CONFIG_KEY_2": "core.fsmonitor",
    "GIT_CONFIG_VALUE_2": "false",
}


def _capture() -> str:
    """The capture folder. A trial collected under the kit's earlier name keeps its capture where that put it."""
    if safe.status(CAPTURE_DIR, "capture.json") is None and safe.status(EARLIER_CAPTURE_DIR, "capture.json"):
        return EARLIER_CAPTURE_DIR
    return CAPTURE_DIR


def _record(config: Config, kind: str) -> dict[str, Any]:
    """The collect step's record, checked. A refusal ends the run as a 0."""
    if config.intake != kind:
        raise Fault(f"the task's intake is {config.intake!r}, not {kind!r}")
    raw = safe.read(_capture(), "capture.json", max_bytes=2**20)
    if raw is None:
        raise Fault(
            f"the collect step left no record in {CAPTURE_DIR}, so the agent's work was not captured; "
            "Harbor's trial log holds the collect step's own output"
        )
    try:
        record = json.loads(raw)
        status, recorded_kind = record["status"], record["kind"]
    except (ValueError, KeyError, TypeError) as exc:
        raise Fault(f"the collect step's record cannot be read: {exc}") from exc
    if status == "refused":
        raise Fail(str(record.get("reason") or "the agent's work could not be captured"))
    if status != "captured" or recorded_kind != kind:
        raise Fault(f"unexpected collect record: status {status!r}, kind {recorded_kind!r}")
    return record


def _git(tree: Path, *arguments: str, stdin: bytes | None = None, env: dict[str, str] | None = None) -> bytes:
    """Run Git as root on the grader's own repository, with its settings pinned."""
    try:
        done = subprocess.run(
            ["git", *arguments],
            cwd=tree,
            env={**_GIT_ENV, **(env or {})},
            input=stdin,
            capture_output=True,
            timeout=1800,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise Fault(f"git {arguments[0]} could not run: {exc}") from exc
    if done.returncode != 0:
        raise Fault(f"git {arguments[0]} failed: {done.stderr[-2000:].decode(errors='replace')}")
    return done.stdout


def _listed(output: bytes) -> list[str]:
    return [os.fsdecode(name) for name in output.split(b"\0") if name]


def _signatures(tree: Path, paths: list[str]) -> dict[str, tuple[int, ...] | None]:
    """What identifies each file's content on disk, to tell afterwards whether it was touched."""
    found: dict[str, tuple[int, ...] | None] = {}
    for path in paths:
        try:
            status = os.lstat(tree / path)
        except OSError:
            found[path] = None
        else:
            found[path] = (status.st_mode, status.st_ino, status.st_size, status.st_mtime_ns)
    return found


def _gitignored(config: Config) -> list[str]:
    """The new files on the graded paths that the repository's ``.gitignore`` files kept out of the change."""
    listed = safe.read(_capture(), "gitignored.list", max_bytes=2**20)
    if not listed:
        return []
    # A list cut off at the collect step's limit ends in the middle of a name.
    names = _listed(listed if listed.endswith(b"\0") else listed[: listed.rfind(b"\0") + 1])
    return [name for name in names if safe.graded(name, config.graded, config.ignored)]


def _links_out(tree: Path, paths: set[str]) -> set[str]:
    """The paths that are links to somewhere outside the tree, however many links lead there."""
    base = os.path.realpath(tree)
    found = set()
    for path in paths:
        full = os.path.join(base, path.rstrip("/"))
        if os.path.islink(full):
            target = os.path.realpath(full)
            if target != base and not target.startswith(base + os.sep):
                found.add(path)
    return found


def apply(*, tree: str | os.PathLike[str] | None = None) -> Path:
    """Apply the captured change to the clean copy and return its folder.

    ``tree`` defaults to the task's ``root`` and must be a Git checkout of the
    baseline with nothing changed. The change is applied by a throwaway user,
    then every path outside the graded ones is put back as it was, and so is a
    graded path that the change turned into a link to somewhere outside the
    tree. Files of the grader's copy that Git ignores, such as installed
    dependencies or a build folder, stay as they are. A change that does not
    apply, or that reaches such a file outside the graded paths, ends the run
    as a 0. So does a change that adds or alters a link on the graded paths
    when the task sets ``allow_symlinks = false``.
    """
    from verifier_kit.session import Session

    config = load()
    record = _record(config, "patch")
    target = Path(tree or config.root)
    patch = safe.read(_capture(), "patch.diff", max_bytes=config.max_bytes)
    if patch is None:
        raise Fault("the capture has a record but no patch")
    digest = record.get("sha256") or ""
    if len(patch) != record.get("bytes") or (digest and hashlib.sha256(patch).hexdigest() != digest):
        raise Fault("the captured patch does not match its record")

    head = _git(target, "rev-parse", "HEAD").decode().strip()
    if not head.startswith(config.baseline) and not config.baseline.startswith(head):
        raise Fault(f"the grader's copy is at {head[:12]}, not at the baseline {config.baseline[:12]}")
    if _git(target, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=all").strip():
        raise Fault("the grader's copy has changes of its own before the agent's are applied")

    # The copy is clean, so whatever is untracked now is the grader's own and ignored by Git.
    own = _signatures(target, _listed(_git(target, "ls-files", "-z", "--others")))
    if patch.strip():
        repository = os.lstat(target / ".git")
        with Session() as session:
            safe.chown_tree(target, session.uid, session.uid, skip=(".git",))
            try:
                applied = session.run(
                    ["git", "apply", "--binary", "--whitespace=nowarn", "-"],
                    stdin=patch,
                    timeout=900,
                    cwd=target,
                    env={key: value for key, value in _GIT_ENV.items() if key not in ("PATH", "HOME")},
                )
            finally:
                safe.chown_tree(target, 0, 0, skip=(".git",))
        after = os.lstat(target / ".git")
        if (after.st_ino, after.st_dev, after.st_uid) != (repository.st_ino, repository.st_dev, repository.st_uid):
            raise Fault("the grader's repository folder was replaced while the change was applied")
        if applied.failed:
            raise Fail(
                "the change does not apply to the starting commit",
                stderr=applied.stderr[-2000:].decode(errors="replace"),
            )

    is_graded = lambda path: safe.graded(path.rstrip("/"), config.graded, config.ignored)  # noqa: E731
    touched = {path for path, now in _signatures(target, list(own)).items() if now != own[path]}
    reached = sorted(path for path in touched if not is_graded(path))
    if reached:
        raise Fail(
            "the change reaches files of the grader's copy outside the graded paths",
            paths=reached[:_LISTED],
            path_count=len(reached),
        )
    untracked = set(_listed(_git(target, "ls-files", "-z", "--others"))) - own.keys()
    changed = set(_listed(_git(target, "ls-files", "-z", "--modified", "--deleted")))
    arrived = {path for path in untracked | changed | touched if is_graded(path)}
    if not config.allow_symlinks:
        refused = sorted(path for path in arrived if os.path.islink(target / path.rstrip("/")))
        if refused:
            raise Fail(
                "the change puts symbolic links on the graded paths, which this task does not allow",
                paths=refused[:_LISTED],
                path_count=len(refused),
            )
    # A link out of the tree would hand root's own reading of a graded path to a file of the grader's.
    links = _links_out(target, arrived)
    dropped = sorted(path for path in untracked | changed | links if path in links or not is_graded(path))
    for path in dropped:
        if path not in changed or path in links:
            safe.remove(target, path.rstrip("/"))
    restore_tracked = [path for path in dropped if path in changed]
    if restore_tracked:
        _git(
            target, "checkout-index", "-f", "-z", "--stdin", stdin=b"\0".join(map(os.fsencode, restore_tracked)) + b"\0"
        )
    still = [
        path
        for path in _listed(_git(target, "ls-files", "-z", "--modified", "--deleted", "--others"))
        if path not in own and not is_graded(path)
    ]
    if still:
        raise Fault(f"paths outside the graded ones could not be put back: {still[:5]}")

    kept = sorted(path for path in untracked | changed | touched if is_graded(path) and path not in links)
    gitignored = _gitignored(config)
    outcome.note(
        intake={
            "kind": "patch",
            "bytes": len(patch),
            "stopped": record.get("stopped"),
            "graded_paths_changed": len(kept),
            "ignored_paths": [f"{path} (a link out of the tree)" if path in links else path for path in dropped][
                :_LISTED
            ],
            "ignored_path_count": len(dropped),
            "gitignored_paths": [name[:300] for name in gitignored[:_LISTED]],
            "gitignored_path_count": len(gitignored),
        }
    )
    return target


def apply_patch(patch: str | os.PathLike[str], *, tree: str | os.PathLike[str] | None = None) -> None:
    """Apply one of the grader's own patches, such as its hidden tests, to the tree.

    Keep the paths it touches out of the graded ones with ``ignored``, so the
    agent's change cannot collide with it. A patch that does not apply is a
    fault of the task.

    The tree's own repository is not consulted: a session that owned the tree
    may have left settings in it, and Git would act on them as root.
    """
    target = Path(tree or load().root)
    with tempfile.TemporaryDirectory(prefix="verifier-kit-git-") as scratch:
        _git(Path(scratch), "init", "-q", ".")
        _git(
            target,
            "apply",
            "--whitespace=nowarn",
            os.fspath(Path(patch).resolve()),
            env={"GIT_DIR": f"{scratch}/.git", "GIT_WORK_TREE": os.fspath(target)},
        )


def restore(source: str | os.PathLike[str], *, tree: str | os.PathLike[str] | None = None) -> list[str]:
    """Copy the grader's own files from ``source`` over the tree, never through a link."""
    return safe.copy(source, Path(tree or load().root))


@dataclass(frozen=True)
class Delivered:
    """The files the agent delivered: regular files on the graded paths, no links."""

    root: Path
    sizes: dict[str, int]

    def __iter__(self) -> Iterator[str]:
        return iter(sorted(self.sizes))

    def __contains__(self, name: object) -> bool:
        return name in self.sizes

    def __len__(self) -> int:
        return len(self.sizes)

    def path(self, name: str) -> Path:
        """Where one delivered file is in the verifier."""
        if name not in self.sizes:
            raise KeyError(name)
        return self.root / name

    def read(self, name: str, *, max_bytes: int = safe.DEFAULT_MAX_BYTES) -> bytes | None:
        """The bytes of one delivered file, or None when it was not delivered."""
        if name not in self.sizes:
            return None
        return safe.read(self.root, name, max_bytes=max_bytes)


# Runs as a throwaway user in an empty folder it owns, with the archive on its
# standard input. It unpacks the graded entries and nothing else.
_UNPACK = r"""
import fnmatch, json, re, sys, tarfile
spec = json.loads(sys.argv[1])
graded = [re.compile(p, re.S) for p in spec["graded"]]
ignored = [re.compile(p, re.S) for p in spec["ignored"]]
reserved = set(spec["reserved"])
files = size = 0
skipped = []
kept = set()

def plain(name):
    while name.startswith("./"):
        name = name[2:]
    return name.rstrip("/")

def on_graded(name):
    if spec["kind"] == "file":
        return name == spec["base"]
    if any(fnmatch.fnmatchcase(part, pattern) for part in name.split("/") for pattern in spec["exclude"]):
        return False
    return name not in reserved and any(p.fullmatch(name) for p in graded) and not any(p.fullmatch(name) for p in ignored)

def wanted(name, member):
    if spec["kind"] == "file":
        return name == spec["base"] and member.isreg()
    if any(fnmatch.fnmatchcase(part, pattern) for part in name.split("/") for pattern in spec["exclude"]):
        return False
    if member.isdir():
        return True
    if name in reserved:
        return False
    return any(p.fullmatch(name) for p in graded) and not any(p.fullmatch(name) for p in ignored)

try:
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as archive:
        for member in archive:
            name = plain(member.name)
            if name in ("", "."):
                continue
            if member.issym() and not spec["allow_symlinks"] and on_graded(name):
                print(json.dumps({"refused": "a symbolic link was delivered on the graded paths, which this task does not allow: %s" % name}))
                sys.exit(3)
            if not wanted(name, member):
                if not member.isdir():
                    skipped.append(name)
                continue
            member.name = name
            if member.islnk() and plain(member.linkname) not in kept:
                # Its content sits under a name that was not delivered; reading it would need to go back in the stream.
                skipped.append("%s (hard link to a file that was not delivered)" % name)
                continue
            if member.isreg():
                files += 1
                size += member.size
                if files > spec["max_files"]:
                    print(json.dumps({"refused": "more than %d files were delivered" % spec["max_files"]}))
                    sys.exit(3)
                if size > spec["max_bytes"]:
                    print(json.dumps({"refused": "the delivered files hold more than %d bytes" % spec["max_bytes"]}))
                    sys.exit(3)
            try:
                archive.extract(member, ".", filter="data")
                if member.isreg() or member.islnk():
                    kept.add(name)
            except tarfile.ReadError:
                raise
            except (tarfile.TarError, OSError, KeyError) as error:
                skipped.append("%s (%s)" % (name, type(error).__name__))
except tarfile.TarError as error:
    print(json.dumps({"refused": "the delivered archive cannot be read: %s" % error}))
    sys.exit(3)
print(json.dumps({"skipped": skipped[:200], "skipped_count": len(skipped)}))
"""


def files() -> Delivered:
    """The files the agent delivered, unpacked at the task's ``root``.

    For ``intake = "files"``, ``root`` becomes a folder holding exactly the
    delivered entries on the graded paths: regular files, the folders around
    them and links that stay inside it. For ``intake = "file"``, ``root`` is the
    one delivered file, or absent. Whatever the verifier's image held at
    ``root`` is removed first, so only what the agent delivered is ever graded.

    More files or bytes than the task allows end the run as a 0, and so does
    a link on the graded paths when the task sets ``allow_symlinks = false``.
    Entries that are not graded, and links or special files that could not be
    unpacked safely, are left out and listed in the details.
    """
    from verifier_kit.session import Session

    config = load()
    kind = config.intake
    if kind not in ("files", "file"):
        raise Fault(f"the task's intake is {kind!r}, not 'files' or 'file'")
    record = _record(config, kind)
    root = Path(config.root)
    parent, base = root.parent, root.name
    try:
        parent.mkdir(parents=True, exist_ok=True)
        safe.remove(parent, base)
    except OSError as exc:
        raise Fault(f"cannot clear {root} before unpacking: {exc}") from exc
    archive = Path(_capture(), "files.tar")
    info = safe.status(_capture(), "files.tar")
    expected = int(record.get("bytes") or 0)
    if info is None:
        if expected:
            raise Fault("the capture has a record but no archive")
        if kind == "files":
            root.mkdir()
        outcome.note(intake={"kind": kind, "files": 0, "bytes": 0, "stopped": record.get("stopped")})
        return Delivered(root if kind == "files" else parent, {})
    digest = record.get("sha256") or ""
    if info.st_size != expected or (digest and _sha256(archive) != digest):
        raise Fault("the captured archive does not match its record")

    staging = root if kind == "files" else parent / f".verifier-kit-intake-{os.urandom(6).hex()}"
    spec = {
        "kind": kind,
        "base": base,
        "graded": [safe._compile(pattern).pattern for pattern in config.graded],
        "ignored": [safe._compile(pattern).pattern for pattern in config.ignored],
        "reserved": sorted(safe.reserved(tuple(config.ignored))),
        "exclude": list(config.exclude),
        "allow_symlinks": config.allow_symlinks,
        "max_files": config.max_files,
        "max_bytes": config.max_bytes,
    }
    try:
        staging.mkdir(mode=0o700)
        with Session() as session:
            os.chown(staging, session.uid, session.uid)
            try:
                unpacked = session.run(
                    [sys.executable, "-I", "-S", "-c", _UNPACK, json.dumps(spec)],
                    stdin=archive,
                    timeout=3600,
                    cwd=staging,
                )
            finally:
                # Taken back before the session closes, which removes what its user still owns in shared folders.
                safe.chown_tree(staging, 0, 0)
        os.chmod(staging, 0o755)
        try:
            said = json.loads(unpacked.stdout.splitlines()[-1]) if unpacked.stdout.strip() else {}
        except ValueError:
            said = {}
        if unpacked.returncode == 3 and isinstance(said, dict) and said.get("refused"):
            raise Fail(str(said["refused"]))
        if unpacked.failed:
            raise Fail(
                "the delivered files could not be unpacked", stderr=unpacked.stderr[-2000:].decode(errors="replace")
            )
        if kind == "file":
            delivered = safe.status(staging, base)
            if delivered is not None and os.path.isfile(staging / base) and not os.path.islink(staging / base):
                os.replace(staging / base, root)
    finally:
        if kind == "file":
            safe.remove(parent, staging.name)

    if kind == "file":
        entry = safe.status(parent, base)
        sizes = {base: entry.st_size} if entry is not None else {}
        folder = parent
    else:
        sizes = {name: entry.st_size for name, entry in safe.regular_files(root)}
        folder = root
    skipped = said.get("skipped", []) if isinstance(said, dict) else []
    outcome.note(
        intake={
            "kind": kind,
            "files": len(sizes),
            "bytes": sum(sizes.values()),
            "stopped": record.get("stopped"),
            "ignored_paths": [str(name)[:300] for name in skipped][:_LISTED],
            "ignored_path_count": said.get("skipped_count", 0) if isinstance(said, dict) else 0,
        }
    )
    return Delivered(folder, sizes)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC), "rb") as source:
        for chunk in iter(lambda: source.read(2**20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def snapshot(path: str | os.PathLike[str]) -> Path:
    """The file a side service wrote at ``path``, as Harbor copied it over.

    A missing snapshot is a fault: the agent cannot reach a side service's
    files, so their absence says the collection failed.
    """
    target = Path(path)
    if target.is_symlink() or not target.is_file():
        raise Fault(f"the snapshot {target} was not collected")
    return target
