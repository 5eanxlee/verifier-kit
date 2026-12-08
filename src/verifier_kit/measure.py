"""Time and memory, measured by the grader from outside the submission.

The numbers come from the operating system's accounting of the command, never
from anything the command reports about itself. Compare a submission with a
baseline taken in the same run on the same machine, and leave the threshold to
the task.

    start = measure.sample(baseline_session, "./bench", timeout=120, repeat=5)
    mine = measure.sample(session, "./bench", timeout=120, repeat=5)
    outcome.check("no slower than 1.2x", mine.wall <= 1.2 * start.wall)
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from verifier_kit.session import Result, Session

__all__ = ["Measurement", "sample"]


@dataclass(frozen=True)
class Measurement:
    """The runs of one command and the median of each measure over them."""

    results: tuple[Result, ...]

    @property
    def ok(self) -> bool:
        return all(result.ok for result in self.results)

    @property
    def wall(self) -> float:
        return statistics.median(result.wall_seconds for result in self.results)

    @property
    def cpu(self) -> float:
        return statistics.median(result.cpu_seconds for result in self.results)

    @property
    def max_rss(self) -> float:
        return statistics.median(result.max_rss_bytes for result in self.results)


def sample(
    session: Session, command: str | Sequence[str], *, timeout: float, repeat: int = 3, warmup: int = 0, **options: Any
) -> Measurement:
    """Run a command ``warmup`` times unmeasured, then ``repeat`` times measured.

    Sampling stops at the first measured run that fails, so check ``ok`` before
    reading the medians.
    """
    if repeat < 1:
        raise ValueError("repeat must be at least 1")
    for _ in range(warmup):
        session.run(command, timeout=timeout, **options)
    results = []
    for _ in range(repeat):
        result = session.run(command, timeout=timeout, **options)
        results.append(result)
        if result.failed:
            break
    return Measurement(tuple(results))
