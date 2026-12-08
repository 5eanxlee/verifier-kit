"""The exceptions that decide how a grading run ends."""

from __future__ import annotations

from typing import Any

__all__ = ["BoundaryError", "Fail", "Fault"]


class Fail(Exception):
    """The submission caused this: the run scores 0 and the reason is recorded.

    Every error the kit raises because of something the submission did derives
    from this class, so an unhandled one ends the run as a 0.
    """

    def __init__(self, reason: str, **details: Any) -> None:
        super().__init__(reason)
        self.reason = reason
        self.details = details


class Fault(Exception):
    """Grading could not be completed: no reward is written.

    Harbor records a trial without a reward as an error, so a fault never
    counts as a score.
    """


class BoundaryError(Fault):
    """The execution boundary could not be set up, verified or cleaned up."""
