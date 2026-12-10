"""A long-running program inside a session.

    with Session(tree) as session:
        with session.service("./server --port 8080", ready=ready.port(8080)) as server:
            reply = http("GET", "http://127.0.0.1:8080/health", timeout=5)

The service starts behind the session's boundary, is waited for until it is
ready, and is always stopped when the block ends. Requests are bounded in time,
so a service that hangs cannot stall the grader.

With ``pipe=True`` the grader talks to the program over its standard input and
output, one line at a time. Otherwise standard output is kept in a file, like
standard error, and read back with :meth:`Service.output`. Both stay readable
after the service has stopped.
"""

from __future__ import annotations

import os
import select
import socket
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from http import client as _http_client
from typing import TYPE_CHECKING, Any

from verifier_kit import outcome
from verifier_kit.errors import BoundaryError, Fail
from verifier_kit.session import (
    DeadlineReached,
    Result,
    _contents,
    _hand_over,
    _kill_cohort,
    _out_of_time,
)

if TYPE_CHECKING:
    from verifier_kit.session import Session

__all__ = ["NotReady", "Response", "Service", "ServiceError", "ServiceTimeout", "http"]


class ServiceError(Fail):
    """The service did not answer in time, closed its output or refused a request."""


class ServiceTimeout(ServiceError):
    """The service did not read, answer or connect within the time allowed."""


class NotReady(ServiceError):
    """The service exited or stayed silent before it was ready."""


def _bounded(timeout: float) -> tuple[float, bool]:
    """Clip a wait to the grading deadline; say whether it was clipped."""
    budget = outcome.remaining()
    if budget is None or timeout <= budget:
        return timeout, False
    if budget <= 0:
        raise _out_of_time()
    return budget, True


class Service:
    """A program started by :meth:`verifier_kit.Session.service`.

    ``ready`` is a callable taking the service and returning True once it can
    be used; :mod:`verifier_kit.ready` has the common ones. It is polled for up to
    ``ready_timeout`` seconds, and a service that exits or stays unready raises
    :class:`NotReady`, which ends an unhandled run as a 0.
    """

    def __init__(
        self,
        session: Session,
        command: str | Sequence[str],
        *,
        ready: Callable[[Service], bool] | None = None,
        ready_timeout: float = 60.0,
        env: Mapping[str, str] | None = None,
        cwd: str | os.PathLike[str] | None = None,
        pipe: bool = False,
    ) -> None:
        self.session = session
        self._command = command
        self._ready = ready
        self._ready_timeout = ready_timeout
        self._env = env
        self._cwd = cwd
        self._pipe = pipe
        self._scope: ExitStack | None = None
        self._process: Any = None
        self._started = 0.0
        self._buffer = b""
        self._to = self._from = -1
        self._out: Any = None
        self._err: Any = None
        self._result: Result | None = None
        self._last: tuple[bytes, bytes] | None = None

    def __enter__(self) -> Service:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()

    @property
    def pid(self) -> int:
        """The process the program runs in, which leads its process group."""
        return self._process.pid

    def start(self) -> None:
        """Start the program and wait until it is ready."""
        if self._scope is not None:
            raise RuntimeError("the service was already started")
        scope = ExitStack()
        directory = self.session._call_dir
        try:
            self._err = scope.enter_context(tempfile.TemporaryFile(dir=directory))
            _hand_over(self._err, self.session.uid)
            if self._pipe:
                child_in, self._to = os.pipe()
                self._from, child_out = os.pipe()
                _hand_over(child_in, self.session.uid)
                _hand_over(child_out, self.session.uid)
                scope.callback(_close, self._to)
                scope.callback(_close, self._from)
                os.set_blocking(self._to, False)
                os.set_blocking(self._from, False)
            else:
                self._out = scope.enter_context(tempfile.TemporaryFile(dir=directory))
                _hand_over(self._out, self.session.uid)
                child_in = os.open(os.devnull, os.O_RDONLY)
                child_out = self._out.fileno()
            self._started = time.monotonic()
            try:
                self._process = self.session._spawn(
                    self._command,
                    env=self._env,
                    cwd=self._cwd,
                    stdin=child_in,
                    stdout=child_out,
                    stderr=self._err,
                    scope=scope,
                    hold=True,
                )
            finally:
                os.close(child_in)
                if self._pipe:
                    os.close(child_out)
        except BaseException:
            scope.close()
            raise
        self._scope = scope
        self.session._services.add(self)
        outcome._began()
        try:
            self._await_ready()
        except BaseException:
            self.stop()
            raise

    def _await_ready(self) -> None:
        if self._ready is None:
            return
        limit, clipped = _bounded(self._ready_timeout)
        end = time.monotonic() + limit
        while True:
            if not self.alive():
                raise NotReady("the service exited before it was ready", stderr=self._tail())
            try:
                if self._ready(self):
                    return
            except OSError:
                pass
            if time.monotonic() >= end:
                if clipped:
                    raise DeadlineReached("the grading deadline was reached while the service was starting")
                raise NotReady(f"the service was not ready within {self._ready_timeout:g} seconds", stderr=self._tail())
            time.sleep(0.1)

    def alive(self) -> bool:
        """Whether the program is still running."""
        return self._scope is not None and not self._process.wait(0)

    def send(self, data: bytes, *, timeout: float = 10.0) -> None:
        """Write to the program's standard input within ``timeout`` seconds."""
        self._need_pipe()
        limit, clipped = _bounded(timeout)
        end = time.monotonic() + limit
        view = memoryview(data)
        while view:
            if not select.select([], [self._to], [], max(0.0, end - time.monotonic()))[1]:
                self._timed_out(clipped, f"the service did not read its input within {timeout:g} seconds")
            try:
                view = view[os.write(self._to, view) :]
            except BlockingIOError:
                continue
            except OSError as exc:
                raise ServiceError("the service closed its input", stderr=self._tail()) from exc

    def readline(self, *, timeout: float = 10.0, max_bytes: int = 2**20) -> bytes:
        """One line of the program's standard output, without its newline."""
        self._need_pipe()
        limit, clipped = _bounded(timeout)
        end = time.monotonic() + limit
        while b"\n" not in self._buffer:
            if len(self._buffer) > max_bytes:
                raise ServiceError(f"the service wrote a line longer than {max_bytes} bytes")
            if not select.select([self._from], [], [], max(0.0, end - time.monotonic()))[0]:
                self._timed_out(clipped, f"the service did not answer within {timeout:g} seconds")
            try:
                chunk = os.read(self._from, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                raise ServiceError("the service closed its output", stderr=self._tail())
            self._buffer += chunk
        line, _, self._buffer = self._buffer.partition(b"\n")
        return line

    def read(self, size: int, *, timeout: float = 10.0) -> bytes:
        """Exactly ``size`` bytes of the program's standard output, for protocols that frame by length."""
        self._need_pipe()
        limit, clipped = _bounded(timeout)
        end = time.monotonic() + limit
        while len(self._buffer) < size:
            if not select.select([self._from], [], [], max(0.0, end - time.monotonic()))[0]:
                self._timed_out(clipped, f"the service did not answer within {timeout:g} seconds")
            try:
                chunk = os.read(self._from, 65536)
            except BlockingIOError:
                continue
            if not chunk:
                raise ServiceError("the service closed its output", stderr=self._tail())
            self._buffer += chunk
        data, self._buffer = self._buffer[:size], self._buffer[size:]
        return data

    def request(self, line: bytes, *, timeout: float = 10.0) -> bytes:
        """Send one line and return the next line the program writes, within ``timeout`` in all."""
        end = time.monotonic() + timeout
        self.send(line.rstrip(b"\n") + b"\n", timeout=timeout)
        return self.readline(timeout=max(0.001, end - time.monotonic()))

    def output(self) -> bytes:
        """Standard output so far, when it is kept in a file; after the stop, all there was."""
        if self._pipe:
            raise RuntimeError("the service's output goes to a pipe; read it with readline()")
        if self._scope is None:
            return self._stopped()[0]
        return _contents(self._out, self.session.limits.output_bytes)[0]

    def errors(self) -> bytes:
        """Standard error so far; after the stop, all there was."""
        if self._scope is None:
            return self._stopped()[1]
        return _contents(self._err, self.session.limits.output_bytes)[0]

    def _stopped(self) -> tuple[bytes, bytes]:
        if self._last is None:
            raise RuntimeError("the service has nothing to read: it was never started, or its stop failed")
        return self._last

    def _keep(self) -> tuple[bytes, bytes, bool]:
        """Read what the program wrote before its files are closed: output, errors, and whether output was cut."""
        cap = self.session.limits.output_bytes
        errors, _ = _contents(self._err, cap)
        output, truncated = (self._buffer, False) if self._out is None else _contents(self._out, cap)
        self._last = (output, errors)
        return output, errors, truncated

    def stop(self) -> Result:
        """Stop the program and everything it started, and return what it wrote."""
        scope, self._scope = self._scope, None
        if scope is None:
            if self._result is None:
                raise RuntimeError("the service was never started")
            return self._result
        session = self.session
        session._services.discard(self)
        process = self._process
        try:
            # A program still running is ended here, by the kit; one that had ended already ended by itself.
            cut = not process.wait(0)
            waited = time.monotonic() - self._started
            process.finish()
            if not session._services and not _kill_cohort(session.uid):
                raise BoundaryError("the service's processes could not be stopped; discard the container")
            elapsed = time.monotonic() - self._started
            output, errors, truncated = self._keep()
            process.check_started(errors, cut=cut, waited=waited, beside=bool(session._services))
            self._result = Result(
                returncode=process.returncode,
                stdout=output,
                stderr=errors,
                truncated=truncated,
                wall_seconds=elapsed,
                cpu_seconds=process.usage.ru_utime + process.usage.ru_stime,
                max_rss_bytes=process.usage.ru_maxrss * 1024,
            )
            return self._result
        finally:
            outcome._ended()
            scope.close()

    def _abandon(self) -> None:
        scope, self._scope = self._scope, None
        if scope is not None:
            try:
                self._process.close()
                self._keep()
            finally:
                outcome._ended()
                scope.close()

    def _need_pipe(self) -> None:
        if self._scope is None:
            raise RuntimeError("the service is not running")
        if not self._pipe:
            raise RuntimeError("start the service with pipe=True to talk over its standard streams")

    def _timed_out(self, clipped: bool, message: str) -> None:
        if clipped:
            raise DeadlineReached("the grading deadline was reached while the submission was running")
        raise ServiceTimeout(message, stderr=self._tail())

    def _tail(self) -> str:
        try:
            return self.errors()[-2000:].decode(errors="replace")
        except (OSError, ValueError):
            return ""


def _close(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


@dataclass(frozen=True)
class Response:
    status: int
    headers: Mapping[str, str]
    body: bytes


def http(
    method: str,
    url: str,
    *,
    body: bytes | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = 10.0,
    max_bytes: int = 16 * 2**20,
) -> Response:
    """One HTTP request with a time limit and a cap on the reply.

    ``timeout`` covers the whole exchange, so a service that answers a byte at
    a time cannot hold the grader. A refused connection, a timeout or an
    oversized reply raises :class:`ServiceError`.
    """
    limit, clipped = _bounded(timeout)
    target = urllib.parse.urlsplit(url)
    if target.scheme != "http" or not target.hostname:
        raise ValueError(f"expected an http:// URL, got {url!r}")
    path = target.path or "/"
    if target.query:
        path += "?" + target.query
    end = time.monotonic() + limit
    connection = _http_client.HTTPConnection(target.hostname, target.port or 80, timeout=limit)
    expired = threading.Event()

    def cut() -> None:
        # A socket's own timeout restarts with every byte, so the exchange as a whole is ended from here.
        expired.set()
        try:
            connection.sock.shutdown(socket.SHUT_RDWR)
        except (AttributeError, OSError):
            pass

    timer: threading.Timer | None = None
    failure: Exception | None = None
    data = b""
    try:
        connection.connect()
        timer = threading.Timer(max(0.0, end - time.monotonic()), cut)
        timer.daemon = True
        timer.start()
        connection.request(method, path, body=body, headers=dict(headers or {}))
        reply = connection.getresponse()
        data = reply.read(max_bytes + 1)
    except (OSError, _http_client.HTTPException) as exc:
        failure = exc
    finally:
        if timer is not None:
            timer.cancel()
        connection.close()
    if expired.is_set() or isinstance(failure, TimeoutError):
        if clipped:
            raise DeadlineReached("the grading deadline was reached while the submission was running") from failure
        raise ServiceTimeout(f"{method} {url} did not finish within {limit:g} seconds") from failure
    if failure is not None:
        raise ServiceError(f"{method} {url} failed: {type(failure).__name__}: {failure}") from failure
    if len(data) > max_bytes:
        raise ServiceError(f"{method} {url} answered with more than {max_bytes} bytes")
    return Response(reply.status, dict(reply.getheaders()), data)
