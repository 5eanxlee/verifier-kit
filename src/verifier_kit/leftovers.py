"""What a throwaway user left where every user may write.

Killing a session's processes and removing its home leaves two things behind
that a later session could read: files in the shared temporary folders, and
System V IPC objects, which outlive the processes that made them.
:func:`remove` clears both for one user, once its processes are gone.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from collections.abc import Iterator, Sequence
from pathlib import Path

from verifier_kit.errors import BoundaryError

__all__ = ["SHARED", "remove"]

SHARED = ("/tmp", "/var/tmp", "/dev/shm", "/dev/mqueue", "/run/lock")

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# How far below a shared folder to follow folders that every user may write to.
_DEPTH = 4
_REMOVE_SECONDS = 60
# SHM_DEST: set in a segment's mode once it has been removed.
_REMOVED = 0o1000

# Runs as the user: only an object's owner, or a process with more rights than root has in a container, may remove it.
_RELEASE = """\
import ctypes, sys
libc = ctypes.CDLL(None)
for item in sys.argv[1:]:
    kind, number = item.split(":")
    if kind == "sem":
        libc.semctl(int(number), 0, 0)
    else:
        getattr(libc, kind + "ctl")(int(number), 0, None)
"""


def remove(uid: int, *, keep: Sequence[str | os.PathLike[str]] = ()) -> None:
    """Remove what the user owns in the shared folders, and its IPC objects.

    ``keep`` names folders to leave alone, such as a session's tree. Whatever
    cannot be removed raises :class:`verifier_kit.BoundaryError`.
    """
    kept = set()
    for path in keep:
        try:
            info = os.lstat(path)
        except OSError:
            continue
        kept.add((info.st_dev, info.st_ino))
    left = []
    for folder in SHARED:
        try:
            fd = os.open(folder, _DIRECTORY)
        except OSError:
            continue
        try:
            for parent, name, is_folder in _owned(fd, uid, kept, 0):
                _delete(parent, name, is_folder)
            left += [f"{name} under {folder}" for _, name, _ in _owned(fd, uid, kept, 0)]
        finally:
            os.close(fd)
    objects = _objects(uid)
    if objects:
        _release(uid, objects)
        left += [f"System V {kind} {number}" for kind, number in _objects(uid)]
    if left:
        raise BoundaryError(f"what a session's user left behind could not be removed: {', '.join(left[:5])}")


def _owned(fd: int, uid: int, kept: set[tuple[int, int]], depth: int) -> Iterator[tuple[int, str, bool]]:
    """Entries the user owns in an open folder, and in the folders below it that any user may write to."""
    entries = []
    with os.scandir(fd) as listing:
        for entry in listing:
            try:
                entries.append((entry.name, entry.stat(follow_symlinks=False)))
            except OSError:
                continue
    for name, info in entries:
        if (info.st_dev, info.st_ino) in kept:
            continue
        if info.st_uid == uid:
            yield fd, name, stat.S_ISDIR(info.st_mode)
        elif stat.S_ISDIR(info.st_mode) and info.st_mode & stat.S_IWOTH and depth < _DEPTH:
            try:
                child = os.open(name, _DIRECTORY, dir_fd=fd)
            except OSError:
                continue
            try:
                yield from _owned(child, uid, kept, depth + 1)
            finally:
                os.close(child)


def _delete(parent: int, name: str, is_folder: bool) -> None:
    """Remove one entry of an open folder. A failure shows when the folder is looked at again."""
    try:
        if not is_folder:
            os.unlink(name, dir_fd=parent)
            return
        # rm is not limited by the tree's depth, and it starts in the open folder, whatever its path has become.
        subprocess.run(
            ["rm", "-rf", "--", name],
            cwd=f"/proc/self/fd/{parent}",
            env={"PATH": _PATH},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_REMOVE_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _objects(uid: int) -> list[tuple[str, int]]:
    """The System V shared memory segments, semaphore sets and message queues the user owns or created.

    A segment already removed, which the kernel lists until the last process attached to it lets go, is left out.
    """
    found = []
    for kind in ("shm", "sem", "msg"):
        try:
            header, *rows = Path(f"/proc/sysvipc/{kind}").read_text().splitlines()
        except (OSError, ValueError):
            continue
        names = header.split()
        for row in rows:
            fields = dict(zip(names, row.split(), strict=False))
            if str(uid) not in (fields.get("uid"), fields.get("cuid")):
                continue
            if kind == "shm" and int(fields.get("perms", "0"), 8) & _REMOVED:
                continue
            found.append((kind, int(fields[names[1]])))
    return found


def _release(uid: int, objects: list[tuple[str, int]]) -> None:
    try:
        subprocess.run(
            [sys.executable, "-I", "-S", "-c", _RELEASE, *(f"{kind}:{number}" for kind, number in objects)],
            user=uid,
            group=uid,
            extra_groups=[],
            cwd="/",
            env={},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_REMOVE_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        pass
