"""Running one of the grader's own programs as a system account of the image.

Some programs a grader needs refuse to run as root: a database server is the
usual one. :func:`run_as` runs such a command as the account the image made for
it, with the private paths closed first and nothing inherited from the grader's
environment.

    run_as("postgres", "pg_ctl -D /var/lib/grader/data -l /var/log/grader/db.log -w start", timeout=120)

It is for the grader's own, trusted programs only. Code of the submission runs
through :class:`verifier_kit.Worker`, :class:`verifier_kit.Session` or :class:`verifier_kit.Service`.
"""

from __future__ import annotations

import os
import pwd
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from verifier_kit._vendor.rewardkit import sandbox
from verifier_kit.errors import BoundaryError, Fault
from verifier_kit.session import _PATH, _SHELL, Result, _contents, _default_private

__all__ = ["run_as"]

_OUTPUT_BYTES = 16 * 2**20


def run_as(
    user: str,
    command: str | Sequence[str],
    *,
    timeout: float,
    env: Mapping[str, str] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    stdin: bytes = b"",
    check: bool = True,
) -> Result:
    """Run a command of the grader's own as ``user``, an account of the image other than root.

    A string runs under ``/bin/sh -c``; a sequence runs as given. ``env`` is
    added to a minimal environment, and the command starts in ``cwd`` or in the
    account's home. Its output goes to files, so a server it leaves running
    cannot hold the grader. With ``check``, a command that fails or does not
    finish within ``timeout`` seconds raises :class:`verifier_kit.Fault`, since the
    grader's own program failing says nothing about the submission. Pass
    ``check=False`` when the command's result depends on what the submission
    did, such as a query over data it wrote, and judge the ``Result`` yourself.
    """
    if sys.platform != "linux" or os.geteuid() != 0:
        raise BoundaryError("run_as needs root in a Linux verifier container")
    try:
        account = pwd.getpwnam(user)
    except KeyError:
        raise Fault(f"the image has no account named {user!r}") from None
    if account.pw_uid == 0:
        raise Fault("run_as is for an account other than root")
    try:
        for path in _default_private():
            sandbox._secure_directory(Path(path), 0o700)
    except (OSError, ValueError) as exc:
        raise BoundaryError(f"cannot close the private paths: {exc}") from exc

    argv = [_SHELL, "-c", command] if isinstance(command, str) else [os.fspath(part) for part in command]
    home = account.pw_dir if os.path.isdir(account.pw_dir) else "/"
    environment = {"PATH": _PATH, "HOME": home, "USER": user, "LOGNAME": user, "LANG": "C.UTF-8", **(env or {})}
    with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        source.write(stdin)
        source.seek(0)
        started = time.monotonic()
        try:
            process = subprocess.Popen(
                argv,
                stdin=source,
                stdout=out,
                stderr=err,
                user=account.pw_uid,
                group=account.pw_gid,
                extra_groups=os.getgrouplist(user, account.pw_gid),
                start_new_session=True,
                cwd=cwd or home,
                env=environment,
            )
        except OSError as exc:
            raise Fault(f"cannot run {argv[0]} as {user}: {exc}") from exc
        try:
            process.wait(timeout=timeout)
            timed_out = False
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        output, truncated = _contents(out, _OUTPUT_BYTES)
        result = Result(
            returncode=process.returncode,
            stdout=output,
            stderr=_contents(err, _OUTPUT_BYTES)[0],
            timed_out=timed_out,
            truncated=truncated,
            wall_seconds=time.monotonic() - started,
        )
    if check and result.failed:
        how = f"did not finish within {timeout:g} seconds" if timed_out else f"ended with status {result.returncode}"
        raise Fault(f"{argv[0]} {how} as {user}: {result.stderr[-2000:].decode(errors='replace')}")
    return result
