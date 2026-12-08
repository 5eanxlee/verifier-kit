"""Reading and writing files that the submission may have shaped.

Every function takes a trusted ``root`` and a path relative to it, and never
follows a symbolic link below the root. Root-run code that touches a tree the
submission wrote or patched should go through this module.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
from collections.abc import Iterable, Iterator
from functools import lru_cache
from pathlib import Path, PurePosixPath

from verifier_kit.errors import Fail

__all__ = [
    "chown_tree",
    "copy",
    "graded",
    "matches",
    "read",
    "regular_files",
    "remove",
    "status",
    "write",
]

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
DEFAULT_MAX_BYTES = 64 * 2**20
MAX_DEPTH = 200


def _parts(relative: str | os.PathLike[str]) -> tuple[str, ...]:
    path = PurePosixPath(os.fspath(relative))
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError(f"expected a relative path without '..': {relative!r}")
    return path.parts


def _descend(root: str | os.PathLike[str], parts: Iterable[str], *, create: bool = False) -> int:
    """Open the directory ``root/parts`` without following a link below root."""
    fd = os.open(root, _DIRECTORY)
    try:
        for part in parts:
            try:
                child = os.open(part, _DIRECTORY | _NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                if not create or isinstance(exc, PermissionError):
                    raise
                # A missing name, or a file or link in the way, becomes a directory.
                try:
                    os.unlink(part, dir_fd=fd)
                except FileNotFoundError:
                    pass
                os.mkdir(part, 0o755, dir_fd=fd)
                child = os.open(part, _DIRECTORY | _NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def status(root: str | os.PathLike[str], relative: str) -> os.stat_result | None:
    """``lstat`` of ``root/relative``, or None when it is absent or behind a link."""
    *parents, name = _parts(relative)
    try:
        fd = _descend(root, parents)
    except OSError:
        return None
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except OSError:
        return None
    finally:
        os.close(fd)


def read(root: str | os.PathLike[str], relative: str, *, max_bytes: int = DEFAULT_MAX_BYTES) -> bytes | None:
    """The bytes of a regular file below root, or None when there is none.

    A link, a special file or a path through a link reads as absent. A file
    over ``max_bytes`` raises :class:`verifier_kit.Fail`.
    """
    *parents, name = _parts(relative)
    try:
        parent = _descend(root, parents)
    except OSError:
        return None
    try:
        fd = os.open(name, os.O_RDONLY | _NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
    except OSError:
        return None
    finally:
        os.close(parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        if info.st_size > max_bytes:
            raise Fail(f"{relative} is {info.st_size} bytes, over the limit of {max_bytes}")
        with open(fd, "rb", closefd=False) as file:
            data = file.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise Fail(f"{relative} is over the limit of {max_bytes} bytes")
        return data
    finally:
        os.close(fd)


def regular_files(
    root: str | os.PathLike[str], *, max_files: int | None = None, max_depth: int = 64
) -> Iterator[tuple[str, os.stat_result]]:
    """Every regular file below root as ``(relative path, lstat)``; links are skipped.

    More than ``max_files`` files, or nesting deeper than ``max_depth``, raises
    :class:`verifier_kit.Fail`.
    """
    base = os.fspath(root)
    count = 0
    for directory, _, names, fd in os.fwalk(base, follow_symlinks=False):
        inner = os.path.relpath(directory, base)
        prefix = "" if inner == "." else inner + "/"
        if prefix.count("/") > max_depth:
            raise Fail(f"the files are nested more than {max_depth} folders deep")
        for name in sorted(names):
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            count += 1
            if max_files is not None and count > max_files:
                raise Fail(f"there are more than {max_files} files")
            yield prefix + name, info


def write(root: str | os.PathLike[str], relative: str, data: bytes, *, mode: int = 0o644) -> None:
    """Write a file below root, replacing whatever is there.

    Parent directories are created. A link or file standing where a directory
    or the file itself belongs is removed first, never written through.
    """
    *parents, name = _parts(relative)
    parent = _descend(root, parents, create=True)
    try:
        _unlink_any(parent, name)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=parent)
        try:
            os.fchmod(fd, mode)
            with open(fd, "wb", closefd=False) as file:
                file.write(data)
        finally:
            os.close(fd)
    finally:
        os.close(parent)


def remove(root: str | os.PathLike[str], relative: str) -> None:
    """Remove a file, link or folder below root; an absent path is not an error."""
    *parents, name = _parts(relative)
    try:
        parent = _descend(root, parents)
    except OSError:
        return
    try:
        _unlink_any(parent, name)
    finally:
        os.close(parent)


def _unlink_any(parent: int, name: str) -> None:
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        shutil.rmtree(name, dir_fd=parent)
    else:
        os.unlink(name, dir_fd=parent)


def copy(source: str | os.PathLike[str], root: str | os.PathLike[str], names: Iterable[str] | None = None) -> list[str]:
    """Copy regular files from a trusted folder over a tree, keeping their modes.

    Use it to put the grader's own files back after the submission's change has
    been applied. Returns the relative paths written.
    """
    written = []
    chosen = names if names is not None else (name for name, _ in regular_files(source))
    for name in chosen:
        path = Path(source, name)
        write(root, name, path.read_bytes(), mode=0o755 if path.stat().st_mode & 0o111 else 0o644)
        written.append(name)
    return written


def chown_tree(
    root: str | os.PathLike[str], uid: int, gid: int, *, read_only: bool = False, skip: Iterable[str] = ()
) -> None:
    """Give a whole tree to one user without following links.

    With ``read_only`` every other user may read the tree and enter its folders
    but not change it. ``skip`` names entries directly below the root to leave
    alone, such as ``.git``.
    """
    skipped = set(skip)

    def settle(name: str, fd: int | None) -> None:
        os.chown(name, uid, gid, dir_fd=fd, follow_symlinks=False)
        if read_only:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode):
                return
            mode = stat.S_IMODE(info.st_mode)
            wanted = (mode | 0o044 | (0o011 if mode & 0o100 or stat.S_ISDIR(info.st_mode) else 0)) & ~0o022
            if wanted != mode:
                os.chmod(name, wanted, dir_fd=fd)

    base = os.fspath(root)
    if os.path.islink(base) or not os.path.isdir(base):
        raise NotADirectoryError(f"{base} is not a plain directory")
    settle(base, None)
    for directory, directories, names, fd in os.fwalk(base, follow_symlinks=False):
        # The walk holds one descriptor for each level it is in.
        if directory.count(os.sep) - base.count(os.sep) >= MAX_DEPTH:
            raise Fail(f"the tree is nested more than {MAX_DEPTH} folders deep")
        if directory == base and skipped:
            directories[:] = [name for name in directories if name not in skipped]
            names = [name for name in names if name not in skipped]
        for name in (*directories, *names):
            settle(name, fd)


@lru_cache(maxsize=512)
def _compile(pattern: str) -> re.Pattern[str]:
    if not any(char in pattern for char in "*?["):
        literal = re.escape(pattern.rstrip("/"))
        return re.compile(f"{literal}(?:/.*)?", re.DOTALL)
    out, i = [], 0
    while i < len(pattern):
        char = pattern[i]
        if pattern.startswith("**/", i) and (i == 0 or pattern[i - 1] == "/"):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i) and (i == 0 or pattern[i - 1] == "/") and i + 2 == len(pattern):
            out.append(".*")
            i += 2
        elif char == "*":
            out.append("[^/]*")
            i += 1
        elif char == "?":
            out.append("[^/]")
            i += 1
        elif char == "[":
            end = pattern.find("]", i + 2)
            if end == -1:
                out.append(re.escape(char))
                i += 1
            else:
                body = pattern[i + 1 : end]
                negate = body[:1] in "!^"
                out.append(
                    "[" + ("^/" if negate else "") + re.escape(body[1:] if negate else body).replace("\\-", "-") + "]"
                )
                i = end + 1
        else:
            out.append(re.escape(char))
            i += 1
    return re.compile("".join(out), re.DOTALL)


def matches(path: str, patterns: Iterable[str]) -> bool:
    """Whether a relative path matches any of the patterns.

    ``*`` and ``?`` stay within one path segment, ``**`` spans any number of
    folders, and a pattern without wildcards names a file or everything below a
    folder. These are the rules of Git's ``:(glob)`` pathspecs.
    """
    return any(_compile(pattern).fullmatch(path) for pattern in patterns)


def graded(path: str, graded_patterns: Iterable[str], ignored_patterns: Iterable[str] = ()) -> bool:
    """Whether a path is graded: it matches ``graded`` and nothing in ``ignored``.

    A file standing where an ``ignored`` pattern expects a folder is not graded
    either, so it cannot block the grader's own files from being placed below it.
    """
    ignored_patterns = tuple(ignored_patterns)
    if path in reserved(ignored_patterns):
        return False
    return matches(path, graded_patterns) and not matches(path, ignored_patterns)


@lru_cache(maxsize=64)
def reserved(ignored_patterns: tuple[str, ...]) -> frozenset[str]:
    """The folders the ``ignored`` patterns lead through: ``a`` and ``a/b`` for ``a/b/**``."""
    found: set[str] = set()
    for pattern in ignored_patterns:
        parts = pattern.rstrip("/").split("/")
        wild = next((i for i, part in enumerate(parts) if any(char in part for char in "*?[")), len(parts))
        # The last literal part of a pattern without wildcards may itself be a file.
        folders = parts[:wild] if wild < len(parts) else parts[:-1]
        found.update("/".join(folders[: i + 1]) for i in range(len(folders)))
    return frozenset(found)
