"""Judging with a model.

Vision uses rewardkit's judges as they are and adds one thing: a default prompt.
A task that judges with a model installs ``harbor-rewardkit`` in its verifier
image; no other task needs it.

    result = judge.ask(
        ["States the refund window in days.", "Does not promise a refund outside the window."],
        files=["/app/reply.md"],
        model="anthropic/claude-opus-5-5",
    )
    for verdict in result.verdicts:
        outcome.check(verdict.name, verdict.met, verdict.reasoning)

A judge that returns no verdict is a fault of the grader, never a 0.
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

from vision import files as safe
from vision.errors import Fault

__all__ = ["CANNOT_ASSESS", "Judgement", "Verdict", "ask", "default_prompt"]

CANNOT_ASSESS = "CANNOT_ASSESS"


@dataclass(frozen=True)
class Verdict:
    """One criterion's answer: the majority of the samples."""

    name: str
    met: bool
    cannot_assess: bool
    reasoning: str
    votes: tuple[bool, ...]


@dataclass(frozen=True)
class Judgement:
    """Every criterion's verdict, and whether the work addressed the judge."""

    verdicts: tuple[Verdict, ...]
    flagged: bool
    warnings: tuple[str, ...]


def default_prompt() -> str:
    """The prompt used when a task supplies none. ``{criteria}`` marks where the criteria go."""
    return resources.files("vision.templates").joinpath("judge-prompt.md").read_text()


def _copies(paths: Sequence[str | os.PathLike[str]], into: Path) -> tuple[str, ...]:
    """Copy the regular files among ``paths`` below ``into`` and return where each path now is.

    Nothing is read through a link, so a path that is one, or lies behind one,
    is shown to the judge as absent.
    """
    shown = []
    for path in paths:
        source = Path(os.path.abspath(os.fspath(path)))
        relative = source.relative_to(source.anchor).as_posix()
        if not relative or relative == ".":
            raise ValueError("the judge cannot be shown the whole filesystem")
        info = safe.status(source.anchor, relative)
        if info is not None and os.path.isdir(source) and not os.path.islink(source):
            for name, _ in safe.regular_files(source):
                data = safe.read(source, name)
                if data is not None:
                    safe.write(into, f"{relative}/{name}", data)
        elif info is not None:
            data = safe.read(source.anchor, relative)
            if data is not None:
                safe.write(into, relative, data)
        shown.append(os.fspath(into / relative))
    return tuple(shown)


def ask(
    criteria: Sequence[Any],
    *,
    files: Sequence[str | os.PathLike[str]],
    model: str,
    prompt: str | os.PathLike[str] | None = None,
    samples: int = 1,
    guard: bool = True,
    reasoning_effort: str = "medium",
    timeout: int = 300,
    reference: str | None = None,
) -> Judgement:
    """Ask a model whether the files meet each criterion.

    ``criteria`` are sentences, each answered yes or no, or rewardkit
    ``Criterion`` objects. ``prompt`` is a file holding the task's own prompt
    with a ``{criteria}`` placeholder; the default prompt is used without it.
    ``samples`` is odd, and each verdict is the majority. ``guard`` also asks
    whether the work contains text addressed to the judge, reported as
    ``flagged``.

    ``files`` are the submission's: files, or folders whose files are all
    shown. The judge is given copies of the regular files among them, read
    without following a link anywhere in their paths, so that a link the
    submission made can never show the judge a file of the grader's.
    ``reference`` is the grader's own and is passed as it is.
    """
    try:
        from rewardkit.judges import arun_llm
        from rewardkit.models import Binary, Criterion, LLMJudge
    except ImportError as exc:
        raise Fault("judging needs the harbor-rewardkit package in the verifier image") from exc
    if samples < 1 or samples % 2 == 0:
        raise ValueError("samples must be odd, so that each verdict has a majority")
    template = Path(prompt).read_text() if prompt is not None else default_prompt()
    if "{criteria}" not in template:
        raise Fault("the judge prompt has no {criteria} placeholder")
    asked = [
        item
        if isinstance(item, Criterion)
        else Criterion(description=str(item), name=f"criterion-{index}", output_format=Binary())
        for index, item in enumerate(criteria, 1)
    ]
    if not asked:
        raise ValueError("give at least one criterion")
    with tempfile.TemporaryDirectory(prefix="vision-judge-") as shown:
        settings = LLMJudge(
            model=model,
            files=_copies(files, Path(shown)),
            guard="flag" if guard else "off",
            on_error="fail",
            reasoning_effort=reasoning_effort,
            timeout=timeout,
            reference=reference,
        )

        async def sample() -> list[Any]:
            return list(
                await asyncio.gather(*(arun_llm(settings, list(asked), None, template) for _ in range(samples)))
            )

        try:
            results = asyncio.run(sample())
        except Exception as exc:
            raise Fault(f"the judge call failed: {type(exc).__name__}: {exc}") from exc

    verdicts = []
    for position in range(len(asked)):
        scores = [result.scores[position] for result in results]
        failed = [score.error for score in scores if score.error]
        if failed:
            raise Fault(f"the judge returned no verdict for {scores[0].name}: {failed[0]}")
        votes = tuple(score.value >= 0.5 for score in scores)
        met = Counter(votes).most_common(1)[0][0]
        chosen = next(score for score, vote in zip(scores, votes, strict=True) if vote == met)
        reasoning = chosen.reasoning or ""
        verdicts.append(
            Verdict(
                name=scores[0].name,
                met=met,
                cannot_assess=not met and reasoning.lstrip().startswith(CANNOT_ASSESS),
                reasoning=reasoning,
                votes=votes,
            )
        )
    flags = [result.guard for result in results if result.guard is not None]
    if any(flag.error for flag in flags):
        raise Fault("the judge returned no verdict on whether the work addressed it")
    warnings = tuple(warning for result in results for warning in result.warnings)
    return Judgement(tuple(verdicts), any(flag.value >= 0.5 for flag in flags), warnings)
