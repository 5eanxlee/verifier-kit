"""One command on files copied into a fresh folder, as a fresh unprivileged user.

``Worker`` suits scripts, small programs and parsers of risky files: every call
gets a new user and a new working directory, and nothing survives it. Use
:class:`verifier_kit.Session` when several commands must share a prepared folder.

``WorkerError`` means the submission failed (it timed out, could not be copied
in, or wrote too much) and ends an unhandled run as a 0. ``WorkerSetupError``
means the boundary failed and ends it without a reward.
"""

from __future__ import annotations

import shlex
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from verifier_kit import leftovers, outcome
from verifier_kit._vendor.rewardkit import sandbox
from verifier_kit._vendor.rewardkit.sandbox import WorkerError, WorkerResult, WorkerSetupError
from verifier_kit.errors import BoundaryError
from verifier_kit.session import Limits, _check_boundary_once, _default_private, _launcher

__all__ = ["Worker", "WorkerError", "WorkerResult", "WorkerSetupError"]


def _private() -> tuple[Path, ...]:
    return tuple(Path(path) for path in _default_private())


@dataclass(frozen=True, kw_only=True)
class Worker(sandbox.Worker):
    """Runs one command as a fresh unprivileged user; the caller scores what comes back.

    ``private_paths`` defaults to the task's ``private_paths`` setting, and the
    command runs under ``limits`` with the signal handling a shell would give
    it. ``env`` is the whole environment; nothing is inherited. Standard output
    and each declared output are capped at ``max_output_bytes``.
    """

    private_paths: tuple[Path, ...] = field(default_factory=_private)
    limits: Limits = field(default_factory=Limits)

    def run(
        self,
        script: str,
        *,
        files: Sequence[Path] = (),
        stdin: bytes = b"",
        outputs: Sequence[str] = (),
        timeout_sec: float = 10,
    ) -> WorkerResult:
        """Run ``script`` with ``/bin/sh -c`` in a fresh working directory.

        ``files`` are copied into that directory by name; links and special
        files are refused. ``outputs`` are paths inside it to read back once
        every process of the worker is gone. A nonzero exit is returned. A
        timeout, a file that cannot be copied in, or too much output raises
        ``WorkerError``; a failed boundary raises ``WorkerSetupError``.
        """
        if not isinstance(script, str) or not script.strip():
            raise ValueError("Provide a nonempty shell script")
        from verifier_kit.session import _settings

        if _settings().isolation == "namespaces":
            raise BoundaryError(
                'Worker does not run in namespaces; in a task with isolation = "namespaces" use a Session'
            )
        _check_boundary_once()
        limited = shlex.join([*_launcher(self.limits, self.env), "/bin/sh", "-c", script])
        return super().run(f"exec {limited}", files=files, stdin=stdin, outputs=outputs, timeout_sec=timeout_sec)

    def _execute(
        self, script: str, stdin_data: bytes, outputs: Sequence[str], timeout_sec: float, scratch: Path, uid: int
    ) -> WorkerResult:
        outcome._began()
        try:
            return super()._execute(script, stdin_data, outputs, timeout_sec, scratch, uid)
        finally:
            outcome._ended()
            # The worker's processes are gone unless stopping them failed, which is reported on its own.
            if not sandbox._live_processes(uid):
                leftovers.remove(uid)
