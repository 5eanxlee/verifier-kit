"""verifier-kit: a grading kit for agent tasks that run on Harbor.

Harbor runs the trial. The kit supplies the parts of grading that are the same
whatever program or language a task is about: running the submission behind a
boundary, taking in its work, and deciding and writing the outcome. A task adds
only what it alone knows.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

from verifier_kit._version import __version__
from verifier_kit.errors import BoundaryError, Fail, Fault

_LAZY = {
    "DeadlineReached": "verifier_kit.session",
    "Limits": "verifier_kit.session",
    "NotReady": "verifier_kit.service",
    "Result": "verifier_kit.session",
    "Session": "verifier_kit.session",
    "Service": "verifier_kit.service",
    "ServiceError": "verifier_kit.service",
    "ServiceTimeout": "verifier_kit.service",
    "Worker": "verifier_kit.worker",
    "WorkerError": "verifier_kit.worker",
    "WorkerResult": "verifier_kit.worker",
    "WorkerSetupError": "verifier_kit.worker",
    "grade": "verifier_kit.outcome",
    "run_as": "verifier_kit.account",
}

__all__ = ["BoundaryError", "Fail", "Fault", "__version__", *sorted(_LAZY)]


def __getattr__(name: str) -> Any:
    if name in _LAZY:
        return getattr(import_module(_LAZY[name]), name)
    raise AttributeError(f"module 'verifier_kit' has no attribute {name!r}")
