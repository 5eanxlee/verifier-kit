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

import io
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
from typing import IO, Any, NamedTuple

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
# A command cut short sooner than this, before the boundary was established, had not begun; later it is a fault.
_START_SECONDS = 10.0
_PIPE_CHUNK = 65536

# Runs as root between the grader and each command, and stays small. It enters the session's namespaces if
# there are any, and forks. Its child gives up root, establishes and checks the boundary, and becomes the
# command. The helper names the child and waits for it. When the child has ended, or on SIGTERM, it ends the
# child and its process group, reaps it and reports how it ended and what it used. Asked to hold, it first
# says that the child has ended and leaves the group running until SIGTERM, as a service's group is left.
#
# The command is thereby the child of a small process: the kernel counts a process's peak memory from the
# size its parent had when it was started, which would otherwise be the grader's own. And the helper alone
# signals the command, while it still holds it unreaped, so no signal can reach a process number that has
# since been given to another process.
_START = """\
import os, sys
import _signal as signal
uid, report, hold, enter = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3] == "hold", sys.argv[4]
watched = {signal.SIGTERM, signal.SIGCHLD}
before = signal.pthread_sigmask(signal.SIG_BLOCK, watched)
for entry in map(int, enter.split(",") if enter else ()):
    os.setns(entry, 0)
    os.close(entry)
child = os.fork()
if child == 0:
    try:
        signal.pthread_sigmask(signal.SIG_SETMASK, before)
        os.close(report)
        os.setsid()
        os.umask(0o022)
        os.setgroups([])
        os.setresgid(uid, uid, uid)
        os.setresuid(uid, uid, uid)
        boundary, sys.argv = sys.argv[5], ["-c", sys.argv[6]]
        exec(compile(boundary, "<boundary>", "exec"), {"__name__": "__main__"})
    except BaseException:
        import traceback
        traceback.print_exc()
    os._exit(1)
null = os.open(os.devnull, os.O_RDWR)
for stream in (0, 1, 2):
    os.dup2(null, stream)
os.write(report, b"%d\\n" % child)
asked = False
while os.waitid(os.P_PID, child, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None:
    if signal.sigwait(watched) == signal.SIGTERM:
        asked = True
        os.kill(child, signal.SIGKILL)
if hold and not asked:
    os.write(report, b"ended\\n")
    signal.sigwait({signal.SIGTERM})
try:
    os.killpg(child, signal.SIGKILL)
except OSError:
    pass
_, status, usage = os.wait4(child, 0)
os.write(report, b"%d %r %r %d\\n" % (status, usage.ru_utime, usage.ru_stime, usage.ru_maxrss))
os._exit(0)
"""

# Runs after the boundary checks, as the session's user: enters the working directory, sets the limits,
# undoes what Python changed for itself at startup (the signals it ignores, and the locale variable it sets
# under a C locale), then becomes the command.
_LIMITED_EXEC = """\
import json, os, resource, signal, sys
plan = json.loads(sys.argv[1])
if plan["cwd"] is not None:
    try:
        os.chdir(plan["cwd"])
    except OSError as exc:
        sys.stderr.write(f"verify: cannot enter {plan['cwd']}: {exc.strerror}\\n")
        sys.exit(126)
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


def _launcher(limits: Limits, env: Mapping[str, str], cwd: str | None = None) -> list[str]:
    """The command prefix that enters ``cwd``, applies ``limits`` and hands on exactly the environment ``env``."""
    plan = {"limits": limits._rlimits(), "ctype": env.get("LC_CTYPE"), "cwd": cwd}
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
        pipes: bool = False,
    ) -> Result:
        """Run one command to completion as the session's user.

        A string runs under ``/bin/sh -c``; a sequence runs as given. The
        command is stopped at ``timeout`` seconds, and the result then has
        ``timed_out`` set. When it returns, no process the command started is
        left, unless a service of this session is running. ``stdin`` is bytes,
        or the path of a file of the grader's to read from. ``stdout`` names a
        file of the grader's to receive standard output instead of memory.

        The command's standard streams are files unless ``pipes`` is set. With
        pipes it cannot seek in them, learn how much input is to come or
        change what it has written, and ``Limits.file_bytes`` does not count
        what it writes to them.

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
            streams: _Pipes | None = None
            out: IO[bytes] | int
            err: IO[bytes] | int
            source: IO[bytes] | int
            if pipes:
                feed: IO[bytes] = io.BytesIO(stdin) if isinstance(stdin, bytes) else scope.enter_context(_source(stdin))
                kept = None if stdout is None else scope.enter_context(_sink(self._call_dir, stdout))
                streams = scope.enter_context(_Pipes(self.uid, feed, kept, self.limits))
                source, out, err = streams.child_in, streams.child_out, streams.child_err
            else:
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
                    source = scope.enter_context(_source(stdin))
            started = time.monotonic()
            outcome._began()
            try:
                process = self._spawn(command, env=env, cwd=cwd, stdin=source, stdout=out, stderr=err, scope=scope)
                if streams is not None:
                    streams.handed()
                timed_out = not process.wait(limit, streams)
                process.finish()
                if not self._services and not _kill_cohort(self.uid):
                    raise BoundaryError("the command's processes could not be stopped; discard the container")
            finally:
                outcome._ended()
            elapsed = time.monotonic() - started
            if streams is not None:
                output, errors, truncated = streams.finish()
            else:
                errors, _ = _contents(err, self.limits.output_bytes)
                output, truncated = (b"", False) if stdout is not None else _contents(out, self.limits.output_bytes)
            process.check_started(errors, cut=timed_out, waited=limit, beside=bool(self._services))
            if timed_out and limit < timeout:
                raise DeadlineReached("the grading deadline was reached while the submission was running")
            return Result(
                returncode=process.returncode,
                stdout=output,
                stderr=errors,
                timed_out=timed_out,
                truncated=truncated,
                wall_seconds=elapsed,
                cpu_seconds=process.usage.ru_utime + process.usage.ru_stime,
                max_rss_bytes=process.usage.ru_maxrss * 1024,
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
        hold: bool = False,
    ) -> _Command:
        argv = [_SHELL, "-c", command] if isinstance(command, str) else [os.fspath(part) for part in command]
        if not argv or not argv[-1 if isinstance(command, str) else 0].strip():
            raise ValueError("the command is empty")
        ready = scope.enter_context(tempfile.TemporaryFile(dir=self._call_dir))
        settings = scope.enter_context(tempfile.TemporaryFile(dir=self._call_dir))
        environment = self._environment(env)
        # Entered by the launcher, as the session's user: root would follow a link the user had put in the way.
        directory = os.path.abspath(cwd if cwd is not None else (self.tree or self.home))
        settings.write(
            json.dumps(
                {
                    "uid": self.uid,
                    "command": [*_launcher(self.limits, environment, directory), *argv],
                    "ready_fd": ready.fileno(),
                    "private_paths": [str(path) for path in self._private],
                    "env": environment,
                }
            ).encode()
        )
        settings.seek(0)
        entries = () if self._space is None else self._space.entries
        report, reporting = os.pipe()
        scope.callback(os.close, report)
        helper = [sys.executable, "-I", "-S", "-c", _START, str(self.uid), str(reporting), "hold" if hold else "end"]
        helper += [",".join(map(str, entries)), sandbox._BOOTSTRAP, str(settings.fileno())]
        try:
            # The helper starts as root, and its child gives root up before the boundary is checked.
            started = subprocess.Popen(
                helper,
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                cwd="/",
                start_new_session=True,
                close_fds=True,
                pass_fds=(ready.fileno(), settings.fileno(), reporting, *entries),
                env={},
            )
        except OSError as exc:
            raise BoundaryError(f"cannot start a command: {exc}") from exc
        finally:
            os.close(reporting)
        process = _Command(started, report, ready)
        scope.callback(process.close)
        return process


class _Usage(NamedTuple):
    ru_utime: float = 0.0
    ru_stime: float = 0.0
    ru_maxrss: int = 0


class _HelperGone(Exception):
    """The helper closed its report."""


class _Command:
    """One command as the kit started it.

    The kit waits for the helper that started it. The helper names the
    command's process and, when the command has ended or the kit asks, ends
    it and its process group and reports how it ended and what it used. The
    helper of a service holds an ended program until it is asked.
    """

    def __init__(self, helper: subprocess.Popen[bytes], report: int, ready: IO[bytes]) -> None:
        self._helper = helper
        self._report = report
        self._ready = ready
        self._read = b""
        self._pid: int | None = None
        self._ended = False
        self.status: int | None = None
        self.usage = _Usage()

    @property
    def pid(self) -> int:
        """The command's own process, which leads its process group."""
        end = time.monotonic() + _START_SECONDS
        while self._pid is None:
            if not self._step(end - time.monotonic(), None):
                raise BoundaryError("the helper that starts a session's commands did not name the command")
        return self._pid

    @property
    def returncode(self) -> int:
        return -signal.SIGKILL if self.status is None else os.waitstatus_to_exitcode(self.status)

    def wait(self, seconds: float, streams: _Pipes | None = None) -> bool:
        """Wait up to ``seconds`` for the command to end, moving ``streams`` meanwhile; say whether it has ended."""
        end = time.monotonic() + seconds
        while not self._ended and self.status is None:
            if not self._step(end - time.monotonic(), streams):
                return False
        return True

    def finish(self) -> None:
        """Have the helper end the command and its process group, reap it and report."""
        if self.status is not None:
            return
        # The helper is the kit's own child and not yet reaped, so the number is still its own.
        os.kill(self._helper.pid, signal.SIGTERM)
        end = time.monotonic() + _REAP_SECONDS
        try:
            while self.status is None:
                if not self._step(end - time.monotonic(), None, reap=False):
                    raise BoundaryError("a stopped command could not be reaped; discard the container")
        except _HelperGone:
            # Asked to stop before it had started anything, the helper ends by the signal itself.
            if self._pid is not None or self._reap() != -signal.SIGTERM:
                raise BoundaryError("the helper that starts a session's commands ended without a report") from None
            self.status = signal.SIGKILL

    def close(self) -> None:
        """End the command if the kit was interrupted before it did."""
        if self.status is None and self._helper.returncode is None:
            try:
                self.finish()
            except BoundaryError:
                pass  # what is left is killed and confirmed when the session closes

    def check_started(self, errors: bytes, *, cut: bool, waited: float, beside: bool) -> None:
        """Raise unless the boundary was established, or the command was ended before it could be.

        ``cut`` says that the kit ended the command, after ``waited`` seconds;
        a command ended that early had not begun. ``beside`` says that a
        service of the session was running: its processes are the same user's
        and can signal the command as it starts. Either way nothing of the
        submission's ran in the command, and it counts as stopped, not as a
        fault.
        """
        self._ready.seek(0)
        marker = self._ready.read()
        if marker == b"ready":
            return
        if marker.startswith(b"ready"):
            raise BoundaryError(f"the session could not start its launcher: {marker[5:].decode(errors='replace')}")
        signalled = self.status is not None and os.WIFSIGNALED(self.status)
        killed = signalled and os.WTERMSIG(self.status or 0) == signal.SIGKILL
        if (cut and killed and waited < _START_SECONDS) or (beside and signalled):
            return
        tail = errors[-2000:].decode(errors="replace")
        raise BoundaryError(f"the session could not establish its protections: {tail}")

    def _step(self, seconds: float, streams: _Pipes | None, *, reap: bool = True) -> bool:
        """Take in the next line of the helper's report within ``seconds``; say whether one came."""
        end = time.monotonic() + seconds
        while b"\n" not in self._read:
            left = max(0.0, end - time.monotonic())
            if streams is not None:
                readable = streams.turn(self._report, left)
            else:
                readable = bool(select.select([self._report], [], [], left)[0])
            if readable:
                data = os.read(self._report, 4096)
                if not data:
                    if reap:
                        self._reap()
                        raise BoundaryError("the helper that starts a session's commands ended without a report")
                    raise _HelperGone
                self._read += data
            elif time.monotonic() >= end:
                return False
        line, _, self._read = self._read.partition(b"\n")
        if self._pid is None:
            self._pid = int(line)
        elif line == b"ended":
            self._ended = True
        else:
            status, user, system, peak = line.split()
            self.usage = _Usage(float(user), float(system), int(peak))
            self.status = int(status)
            self._reap()
        return True

    def _reap(self) -> int:
        """Collect the helper, which has ended or is ending; return how it exited."""
        if self._helper.returncode is None:
            self._helper.returncode = os.waitstatus_to_exitcode(os.waitpid(self._helper.pid, 0)[1])
        return self._helper.returncode


class _Pipes:
    """A command's standard streams as pipes, fed and drained while it runs.

    ``feed`` is what the command reads. Standard output goes to ``kept``, a
    file of the grader's, or to memory when there is none; standard error goes
    to memory. What is over the limits is read and dropped, so that the
    command is not held up.
    """

    def __init__(self, uid: int, feed: IO[bytes], kept: IO[bytes] | None, limits: Limits) -> None:
        self._feed = feed
        self._kept = kept
        self._cap = limits.output_bytes
        self._room = limits.file_bytes
        self._chunk = b""
        self._output = bytearray()
        self._errors = bytearray()
        self._written = 0
        self._truncated = False
        self.child_in = self.child_out = self.child_err = self._to = self._out = self._err = -1
        try:
            self.child_in, self._to = os.pipe()
            self._out, self.child_out = os.pipe()
            self._err, self.child_err = os.pipe()
            for end in (self.child_in, self.child_out, self.child_err):
                _hand_over(end, uid)
            for end in (self._to, self._out, self._err):
                os.set_blocking(end, False)
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> _Pipes:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        for name in ("child_in", "child_out", "child_err", "_to", "_out", "_err"):
            self._shut(name)

    def handed(self) -> None:
        """The command has its ends of the pipes; the grader lets go of its copies."""
        for name in ("child_in", "child_out", "child_err"):
            self._shut(name)

    def turn(self, watched: int, seconds: float) -> bool:
        """Move what can be moved, waiting up to ``seconds`` for any of it; say whether ``watched`` became readable."""
        readers = [end for end in (watched, self._out, self._err) if end >= 0]
        writers = [self._to] if self._to >= 0 else []
        if not readers and not writers:
            time.sleep(seconds)
            return False
        readable, writable, _ = select.select(readers, writers, [], seconds)
        if writable:
            self._give()
        for name in ("_out", "_err"):
            if getattr(self, name) in readable:
                self._take(name)
        return watched in readable

    def finish(self) -> tuple[bytes, bytes, bool]:
        """What the command wrote, with what it left in the pipes: output, errors, and whether output was cut."""
        self._shut("_to")
        for name in ("_out", "_err"):
            # A process that outlived the command may still be writing; what it has not written by now is not kept.
            for _ in range(1024):
                if not self._take(name):
                    break
        self.close()
        return bytes(self._output), bytes(self._errors), self._truncated

    def _give(self) -> None:
        try:
            for _ in range(16):
                if not self._chunk:
                    self._chunk = self._feed.read(_PIPE_CHUNK)
                    if not self._chunk:
                        self._shut("_to")
                        return
                self._chunk = self._chunk[os.write(self._to, self._chunk) :]
        except BlockingIOError:
            return
        except OSError:
            self._shut("_to")  # the command closed its input

    def _take(self, name: str) -> bool:
        """Read some of one stream; say whether more may be waiting."""
        end = getattr(self, name)
        if end < 0:
            return False
        try:
            for _ in range(16):
                data = os.read(end, _PIPE_CHUNK)
                if not data:
                    self._shut(name)
                    return False
                self._keep(name, data)
        except BlockingIOError:
            return False
        except OSError:
            self._shut(name)
            return False
        return True

    def _keep(self, name: str, data: bytes) -> None:
        if name == "_err":
            self._errors += data[: max(0, self._cap - len(self._errors))]
        elif self._kept is None:
            room = max(0, self._cap - len(self._output))
            self._output += data[:room]
            self._truncated |= len(data) > room
        else:
            room = len(data) if self._room is None else max(0, self._room - self._written)
            self._kept.write(data[:room])
            self._written += min(len(data), room)
            self._truncated |= len(data) > room

    def _shut(self, name: str) -> None:
        end = getattr(self, name)
        if end >= 0:
            setattr(self, name, -1)
            os.close(end)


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


def _source(path: str | os.PathLike[str]) -> IO[bytes]:
    """A file of the grader's for a command to read from."""
    return open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC), "rb")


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
