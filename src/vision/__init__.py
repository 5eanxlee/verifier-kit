"""Vision: a grading kit for agent tasks that run on Harbor.

Harbor runs the trial. Vision supplies the parts of grading that are the same
whatever program or language a task is about: running the submission behind a
boundary, taking in its work, and deciding and writing the outcome. A task adds
only what it alone knows.
"""

from __future__ import annotations

from importlib import import_module
from typing import Any

from vision._version import __version__
from vision.errors import BoundaryError, Fail, Fault

_LAZY = {
    "DeadlineReached": "vision.session",
    "Limits": "vision.session",
    "NotReady": "vision.service",
    "Result": "vision.session",
    "Session": "vision.session",
    "Service": "vision.service",
    "ServiceError": "vision.service",
    "ServiceTimeout": "vision.service",
    "Worker": "vision.worker",
    "WorkerError": "vision.worker",
    "WorkerResult": "vision.worker",
    "WorkerSetupError": "vision.worker",
    "grade": "vision.outcome",
}

__all__ = ["BoundaryError", "Fail", "Fault", "__version__", *sorted(_LAZY)]


def __getattr__(name: str) -> Any:
    if name in _LAZY:
        return getattr(import_module(_LAZY[name]), name)
    raise AttributeError(f"module 'vision' has no attribute {name!r}")
