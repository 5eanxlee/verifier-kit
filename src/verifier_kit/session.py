"""Several commands in one prepared folder, as one throwaway unprivileged user.

A :class:`Session` suits repositories and large deliverables: the grader
prepares a folder, hands it to a fresh user, and builds, tests and measures in
it over several commands. The user cannot read the tests, write the reward or
gain privileges, runs under limits, and every process it started is killed and
confirmed dead before the session closes.

    with Session("/app") as run:
        if run("go build ./...", timeout=600).failed:
            outcome.fail("the build failed")
        tests = run("go test -json ./...", timeout=1800)

For one command on a few files that can be copied in, :class:`verifier_kit.Worker`
is simpler.
"""

from __future__ import annotations

import json
import os
import resource
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from verifier_kit import files, leftovers, namespaces, outcome
from verifier_kit._vendor.rewardkit import sandbox
from verifier_kit.errors import BoundaryError, DeadlineReached, Fault

__all__ = ["DeadlineReached", "Limits", "Result", "Session"]

_SHELL = "/bin/sh"
_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# Each session's folders of root's are here: every user may list the way to its home, and only root may change it.
_HOMES = Path("/run/verifier-kit")
_KILL_SECONDS = 30.0
_DISCARD_SECONDS = 600.0
_SWEEP_SECONDS = 5.0
_REAP_SECONDS = 5.0

# Runs after the boundary checks, as the session's user: sets the limits, undoes
# what Python changed for itself at startup (the signals it ignores, and the
# locale variable it sets under a C locale), then becomes the command.
_LIMITED_EXEC = """\
import json, os, resource, signal, sys
plan = json.loads(sys.argv[1])
for name, value in plan["limits"].items():
    resource.setrlimit(getattr(resource, name), (value, value))
for name in ("SIGPIPE", "SIGXFSZ", "SIGXFZ"):
    if hasattr(signal, name):
        signal.signal(getattr(signal, name), signal.SIG_DFL)
if plan["ctype"] is None:
    os.environ.pop("LC_CTYPE", None)
else:
    os.environ["LC_CTYPE"] = plan["ctype"]
argv = sys.argv[2:]
try:
    os.execvp(argv[0], argv)
except OSError as exc:
    sys.stderr.write(f"verify: cannot run {argv[0]}: {exc.strerror}\\n")
    sys.exit(127 if isinstance(exc, FileNotFoundError) else 126)
"""


def _launcher(limits: Limits, env: Mapping[str, str]) -> list[str]:
    """The command prefix that applies ``limits`` and hands on exactly the environment ``env``."""
    plan = {"limits": limits._rlimits(), "ctype": env.get("LC_CTYPE")}
    return [sys.executable, "-I", "-S", "-c", _LIMITED_EXEC, json.dumps(plan)]


_open: set[Session] = set()
_checked = False


@dataclass(frozen=True, kw_only=True)
class Limits:
    """Limits on what a session's user may consume. ``None`` leaves one unset.

    ``processes`` counts every process and thread of the session's user.
    ``file_bytes`` caps any single file it writes, captured output included.
    ``address_space_bytes`` caps virtual memory per process; leave it unset for
    runtimes that reserve large address ranges, such as Go, the JVM and Node.
    ``output_bytes`` is how much of stdout and of stderr is kept in memory.
    """

    processes: int | None = 4096
    file_bytes: int | None = 4 * 2**30
    address_space_bytes: int | None = None
    cpu_seconds: int | None = None
    open_files: int | None = None
    output_bytes: int = 64 * 2**20

    def _rlimits(self) -> dict[str, int]:
        pairs = {
            "RLIMIT_NPROC": self.processes,
            "RLIMIT_FSIZE": self.file_bytes,
            "RLIMIT_AS": self.address_space_bytes,
            "RLIMIT_CPU": self.cpu_seconds,
            "RLIMIT_NOFILE": self.open_files,
            "RLIMIT_CORE": 0,
        }
        return {name: value for name, value in pairs.items() if value is not None}


@dataclass(frozen=True)
class Result:
    """What one command did. Everything here is the submission's word, not a verdict.

    ``wall_seconds``, ``cpu_seconds`` and ``max_rss_bytes`` are measured by the
    grader from outside the command. ``max_rss_bytes`` is the largest resident
    size of any single process the command waited for.
    """

    returncode: int
    stdout: bytes
    stderr: bytes
    timed_out: bool = False
    truncated: bool = False
    wall_seconds: float = 0.0
    cpu_seconds: float = 0.0
    max_rss_bytes: int = 0

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.truncated

    @property
    def failed(self) -> bool:
        return not self.ok

    @property
    def text(self) -> str:
        return self.stdout.decode(errors="replace")


class Session:
    """A throwaway unprivileged user and the folder it works in.

    ``tree`` is the prepared folder. With ``owner="session"`` it is given to the
    session's user, who may change it. With ``owner="root"`` it becomes root's
    and read-only to everyone else; the user then writes only under its home.
    ``env`` is added to a minimal environment; nothing is inherited from the
    grader. ``private_paths`` are closed to every other user before anything
    runs.

    In a task that sets ``isolation = "namespaces"`` the session also has its
    own temporary folders, shared memory, message queues, view of the running
    processes and loopback network, so that it shares none of them with a
    session open at the same time. ``share`` names folders under ``/tmp``,
    ``/var/tmp``, ``/run/lock`` or ``/dev/shm`` that it must see as the grader
    does; the tree is always seen. ``network="shared"`` leaves it on the
    container's network, for a server the grader has to reach or a service of
    the grader's that it has to reach.

    Open it with ``with``. Closing kills everything the user started and
    confirms it is gone, then removes what the user still owns in the shared
    temporary folders and its System V IPC objects, so that nothing passes from
    one session to the next. The tree is kept. If any of this cannot be done
    the session raises :class:`verifier_kit.BoundaryError` and the run ends without a
    reward.
    """

    def __init__(
        self,
        tree: str | os.PathLike[str] | None = None,
        *,
        owner: str = "session",
        env: Mapping[str, str] | None = None,
        limits: Limits | None = None,
        private_paths: Sequence[str | os.PathLike[str]] | None = None,
        network: str | None = None,
        share: Sequence[str | os.PathLike[str]] = (),
    ) -> None:
        if owner not in ("session", "root"):
            raise ValueError("owner is 'session' or 'root'")
        if network not in (None, "private", "shared"):
            raise ValueError("network is 'private' or 'shared'")
        self.tree = Path(tree) if tree is not None else None
        self.owner = owner
        self.limits = limits or Limits()
        self._env = dict(env or {})
        self._private = tuple(Path(path) for path in (private_paths or _default_private()))
        self.network = network
        self._share = tuple(share)
        self._space: namespaces.Space | None = None
        self._stack: ExitStack | None = None
        self._services: set[Any] = set()
        self.uid = -1
        self.home = Path()
        self._call_dir = Path()

    def __enter__(self) -> Session:
        if sys.platform != "linux" or os.geteuid() != 0:
            raise BoundaryError("a session needs root in a Linux verifier container")
        # The session's user cannot raise a limit above the container's own, and its commands would all fail.
        for name, value in self.limits._rlimits().items():
            ceiling = resource.getrlimit(getattr(resource, name))[1]
            if ceiling != resource.RLIM_INFINITY and value > ceiling:
                raise Fault(f"the limit {name} = {value} is above the container's own limit of {ceiling}")
        _check_boundary_once()
        stack = ExitStack()
        try:
            owners = {sandbox._secure_directory(path, 0o700) for path in self._private}
            self.uid, self._call_dir = stack.enter_context(sandbox._fresh_uid(owners))
            base = _base(self.uid)
            stack.callback(_discard, self.uid)
            self.home = base / "home"
            os.mkdir(self.home, 0o700)
            os.chown(self.home, self.uid, self.uid)
            if _settings().isolation == "namespaces":
                shared = [*self._share, *([] if self.tree is None else [self.tree])]
                self._space = namespaces.open_space(base, own_network=self.network != "shared", shared=shared)
                stack.callback(self._space.close)
            elif self.network == "private":
                raise BoundaryError('a network of its own needs isolation = "namespaces" in the task\'s settings')
            if self.tree is not None:
                if self.owner == "session":
                    files.chown_tree(self.tree, self.uid, self.uid)
                else:
                    files.chown_tree(self.tree, 0, 0, read_only=True)
        except BaseException as exc:
            stack.close()
            if isinstance(exc, (OSError, ValueError, sandbox.WorkerSetupError)):
                raise BoundaryError(f"cannot open a session: {exc}") from exc
            raise
        self._stack = stack
        _open.add(self)
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def __call__(self, command: str | Sequence[str], **options: Any) -> Result:
        return self.run(command, **options)

    def close(self) -> None:
        """Kill everything the session's user started and release the user."""
        stack, self._stack = self._stack, None
        if stack is None:
            return
        _open.discard(self)
        for service in list(self._services):
            try:
                service._abandon()
            except OSError:
                pass  # everything the user started is killed and confirmed below
        self._services.clear()
        try:
            dead = _kill_cohort(self.uid)
            try:
                if dead:
                    leftovers.remove(self.uid, keep=() if self.tree is None else (self.tree,))
            finally:
                stack.close()
        except (sandbox.WorkerSetupError, OSError, subprocess.SubprocessError) as exc:
            raise BoundaryError(f"a session could not be closed: {exc}") from exc
        if not dead:
            raise BoundaryError("the session's processes could not be stopped; discard the container")

    def run(
        self,
        command: str | Sequence[str],
        *,
        timeout: float,
        stdin: bytes | str | os.PathLike[str] = b"",
        env: Mapping[str, str] | None = None,
        cwd: str | os.PathLike[str] | None = None,
        stdout: str | os.PathLike[str] | None = None,
    ) -> Result:
        """Run one command to completion as the session's user.

        A string runs under ``/bin/sh -c``; a sequence runs as given. The
        command is stopped at ``timeout`` seconds, and the result then has
        ``timed_out`` set. When it returns, no process the command started is
        left, unless a service of this session is running. ``stdin`` is bytes,
        or the path of a file of the grader's to read from. ``stdout`` names a
        file of the grader's to receive standard output instead of memory.

        A command cut short by the grading deadline raises
        :class:`DeadlineReached`, which ends the run as the task's
        ``on_deadline`` setting says.
        """
        if self._stack is None:
            raise RuntimeError("the session is not open")
        if timeout <= 0:
            raise ValueError("timeout must be positive")
        budget = outcome.remaining()
        limit = timeout if budget is None else min(timeout, budget)
        if limit <= 0:
            raise _out_of_time()

        with ExitStack() as scope:
            out = scope.enter_context(_sink(self._call_dir, stdout))
            err = scope.enter_context(tempfile.TemporaryFile(dir=self._call_dir))
            _hand_over(err, self.uid)
            if stdout is None:
                _hand_over(out, self.uid)
            if isinstance(stdin, bytes):
                source = scope.enter_context(tempfile.TemporaryFile(dir=self._call_dir))
                source.write(stdin)
                source.seek(0)
                _hand_over(source, self.uid)
            else:
                source = scope.enter_context(open(os.open(stdin, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC), "rb"))
            started = time.monotonic()
            outcome._began()
            try:
                process, ready = self._spawn(
                    command, env=env, cwd=cwd, stdin=source, stdout=out, stderr=err, scope=scope
                )
                status, usage = _wait(process.pid, limit)
                timed_out = status is None
                try:
                    if self._services:
                        _signal_group(process.pid)
                    elif not _kill_cohort(self.uid):
                        raise BoundaryError("the command's processes could not be stopped; discard the container")
                    if timed_out:
                        status, usage = _wait(process.pid, _REAP_SECONDS)
                        if status is None:
                            raise BoundaryError("a stopped command could not be reaped; discard the container")
                finally:
                    process.returncode = os.waitstatus_to_exitcode(status) if status is not None else -signal.SIGKILL
            finally:
                outcome._ended()
            elapsed = time.monotonic() - started
            errors, _ = _contents(err, self.limits.output_bytes)
            _check_started(ready, errors)
            if timed_out and limit < timeout:
                raise DeadlineReached("the grading deadline was reached while the submission was running")
            output, truncated = (b"", False) if stdout is not None else _contents(out, self.limits.output_bytes)
            return Result(
                returncode=process.returncode,
                stdout=output,
                stderr=errors,
                timed_out=timed_out,
                truncated=truncated,
                wall_seconds=elapsed,
                cpu_seconds=(usage.ru_utime + usage.ru_stime) if usage else 0.0,
                max_rss_bytes=usage.ru_maxrss * 1024 if usage else 0,
            )

    def service(self, command: str | Sequence[str], **options: Any) -> Any:
        """Start a long-running program in this session; see :class:`verifier_kit.Service`."""
        from verifier_kit.service import Service

        return Service(self, command, **options)

    def read(self, relative: str, *, max_bytes: int = files.DEFAULT_MAX_BYTES) -> bytes | None:
        """A regular file below the tree, read without following links, or None."""
        if self.tree is None:
            raise RuntimeError("the session has no tree")
        return files.read(self.tree, relative, max_bytes=max_bytes)

    def _environment(self, extra: Mapping[str, str] | None) -> dict[str, str]:
        return {
            "PATH": _PATH,
            "HOME": str(self.home),
            "TMPDIR": str(self.home),
            "LANG": "C.UTF-8",
            "USER": "verifier-kit",
            "LOGNAME": "verifier-kit",
            **self._env,
            **(extra or {}),
        }

    def _spawn(
        self,
        command: str | Sequence[str],
        *,
        env: Mapping[str, str] | None,
        cwd: str | os.PathLike[str] | None,
        stdin: IO[bytes] | int,
        stdout: IO[bytes] | int,
        stderr: IO[bytes] | int,
        scope: ExitStack,
    ) -> tuple[subprocess.Popen[bytes], IO[bytes]]:
        argv = [_SHELL, "-c", command] if isinstance(command, str) else [os.fspath(part) for part in command]
        if not argv or not argv[-1 if isinstance(command, str) else 0].strip():
            raise ValueError("the command is empty")
        ready = scope.enter_context(tempfile.TemporaryFile(dir=self._call_dir))
        settings = scope.enter_context(tempfile.TemporaryFile(dir=self._call_dir))
        environment = self._environment(env)
        settings.write(
            json.dumps(
                {
                    "uid": self.uid,
                    "command": [*_launcher(self.limits, environment), *argv],
                    "ready_fd": ready.fileno(),
                    "private_paths": [str(path) for path in self._private],
                    "env": environment,
                }
            ).encode()
        )
        settings.seek(0)
        directory = Path(cwd) if cwd is not None else (self.tree or self.home)
        bootstrap = [sys.executable, "-I", "-S", "-c", sandbox._BOOTSTRAP, str(settings.fileno())]
        identity: dict[str, Any]
        handed: tuple[int, ...] = (ready.fileno(), settings.fileno())
        if self._space is None:
            identity = {"user": self.uid, "group": self.uid, "extra_groups": [], "cwd": directory}
        else:
            handed += self._space.entries
            # The command starts as root for as long as it takes to enter the namespaces, and gives root up there.
            bootstrap = self._space.enter(self.uid, directory, bootstrap[1:])
            identity = {"cwd": "/"}
        try:
            process = subprocess.Popen(
                bootstrap,
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                **identity,
                start_new_session=True,
                close_fds=True,
                pass_fds=handed,
                env={},
                umask=0o022,
            )
        except OSError as exc:
            raise BoundaryError(f"cannot start a command as the session's user in {directory}: {exc}") from exc
        return process, ready


def _out_of_time() -> Exception:
    """What ends a run whose deadline leaves no time for the submission's next step."""
    return DeadlineReached("the grading deadline was reached before the submission could finish")


def _settings() -> Any:
    from verifier_kit import config

    return config.load(required=False)


def _default_private() -> tuple[str, ...]:
    return _settings().private_paths


def _base(uid: int) -> Path:
    """A folder of root's for one session's home, new and empty.

    Every folder on the way to it may be listed by any user, since a program
    may read each folder of its own path, and none may be changed by the
    session's user, so the path to the home always leads to the home.
    """
    os.makedirs(_HOMES, mode=0o755, exist_ok=True)
    kept = os.lstat(_HOMES)
    if not stat.S_ISDIR(kept.st_mode) or kept.st_uid != 0:
        raise BoundaryError(f"{_HOMES} is not a folder of root's")
    os.chmod(_HOMES, 0o755)
    # A session with this number that was cut short may have left its folder.
    _discard(uid)
    base = _HOMES / _folder(uid)
    os.mkdir(base, 0o755)
    os.chmod(base, 0o755)
    return base


def _folder(uid: int) -> str:
    """The name of a session's folder: as long for one user as for any other.

    The home's path is in every command's environment twice, as HOME and as
    TMPDIR. A program's stack begins after its environment, so an environment
    whose size varied with the user would shift what a program measures about
    itself, such as a count of instructions, from one session to the next.
    """
    return f"{uid:010d}"


def _discard(uid: int) -> None:
    """Remove a session's folder of root's and all it holds, however deep the user nested it."""
    try:
        parent = os.open(_HOMES, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return
    try:
        # rm is not limited by the tree's depth, and it starts in the open folder, whatever its path has become.
        subprocess.run(
            ["rm", "-rf", "--", _folder(uid)],
            cwd=f"/proc/self/fd/{parent}",
            env={"PATH": _PATH},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_DISCARD_SECONDS,
        )
        try:
            os.stat(_folder(uid), dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return
        raise OSError(f"{_HOMES / _folder(uid)} could not be removed")
    finally:
        os.close(parent)


def _hand_over(stream: IO[bytes] | int, uid: int) -> None:
    """Give one of the kit's own stream files to the session's user.

    A program may reopen its standard streams by path, as ``echo x > /dev/stderr``
    does, and the kernel then checks the file's owner again.
    """
    os.fchown(stream if isinstance(stream, int) else stream.fileno(), uid, uid)


def _sink(directory: Path, target: str | os.PathLike[str] | None) -> IO[bytes]:
    if target is None:
        return tempfile.TemporaryFile(dir=directory)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC
    return open(os.open(target, flags, 0o600), "wb")


def _wait(pid: int, seconds: float) -> tuple[int | None, Any]:
    """Wait for a child up to ``seconds``; return its status and resource usage."""
    try:
        pidfd = os.pidfd_open(pid)
    except OSError:
        pidfd = -1
    try:
        if pidfd >= 0:
            if not select.select([pidfd], [], [], seconds)[0]:
                return None, None
        else:
            end = time.monotonic() + seconds
            while os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
                if time.monotonic() >= end:
                    return None, None
                time.sleep(0.01)
        _, status, usage = os.wait4(pid, 0)
        return status, usage
    finally:
        if pidfd >= 0:
            os.close(pidfd)


def _signal_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _kill_cohort(uid: int, seconds: float = _KILL_SECONDS) -> bool:
    """Kill every process of a user and confirm none is left."""
    end = time.monotonic() + seconds
    while True:
        if _sweep(uid) and not sandbox._live_processes(uid):
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.01)


def _sweep(uid: int) -> bool:
    """Run the kill helper as the user; it signals every process of that user at once."""
    try:
        done = subprocess.run(
            [sys.executable, "-I", "-S", "-c", sandbox._SWEEP, str(uid)],
            cwd="/",
            env={},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            timeout=_SWEEP_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return done.returncode == 0


def _check_boundary_once() -> None:
    """Verify the boundary before the first session of a grading run does any work."""
    global _checked
    if _checked or not outcome._run.selfcheck:
        return
    _checked = True
    from verifier_kit import selfcheck

    selfcheck.run()


def _contents(stream: IO[bytes], limit: int) -> tuple[bytes, bool]:
    stream.seek(0)
    data = stream.read(limit + 1)
    return data[:limit], len(data) > limit


def _check_started(ready: IO[bytes], errors: bytes) -> None:
    ready.seek(0)
    marker = ready.read()
    if marker == b"ready":
        return
    tail = errors[-2000:].decode(errors="replace")
    if marker.startswith(b"ready"):
        raise BoundaryError(f"the session could not start its launcher: {marker[5:].decode(errors='replace')}")
    raise BoundaryError(f"the session could not establish its protections: {tail}")


def _close_all() -> None:
    """Close every open session; used when a grading run ends."""
    errors = []
    for session in list(_open):
        try:
            session.close()
        except BoundaryError as exc:
            errors.append(str(exc))
    if errors:
        raise BoundaryError("; ".join(errors))
