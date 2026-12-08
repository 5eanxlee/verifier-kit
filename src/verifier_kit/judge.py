"""Judging with a model.

The kit uses rewardkit's judges as they are and adds one thing: a default prompt,
whose verdicts are MET, UNMET and CANNOT_ASSESS. A task that judges with a model
installs ``harbor-rewardkit`` in its verifier image; no other task needs it.

    result = judge.ask(
        ["States the refund window in days.", "Does not promise a refund outside the window."],
        request=Path("/tests/request.md").read_text(),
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
from collections.abc import Sequence
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

from verifier_kit import files as safe
from verifier_kit.errors import Fault

__all__ = ["CANNOT_ASSESS", "MET", "UNMET", "Judgement", "Verdict", "ask", "default_prompt"]

MET = "MET"
UNMET = "UNMET"
CANNOT_ASSESS = "CANNOT_ASSESS"


class _Verdicts:
    """The three verdicts, as a rewardkit output format."""

    def normalize(self, raw: Any) -> float:
        # rewardkit asks again after a reply it cannot read, so a stray word is never taken for UNMET.
        if raw not in (MET, UNMET, CANNOT_ASSESS):
            raise ValueError(f"{raw!r} is not one of the verdicts {self.prompt_fragment()}")
        return 1.0 if raw == MET else 0.0

    def prompt_fragment(self) -> str:
        return f'"{MET}", "{UNMET}" or "{CANNOT_ASSESS}"'

    def json_schema(self) -> dict[str, Any]:
        # rewardkit may show the first value as every criterion's example.
        return {"type": "string", "enum": [UNMET, MET, CANNOT_ASSESS]}


@dataclass(frozen=True)
class Verdict:
    """One criterion's verdict, decided by the samples.

    ``met`` is true where more than half the samples returned MET, and
    ``votes`` says which did. ``cannot_assess`` is true where the criterion is
    not met and at least as many samples lacked evidence as returned UNMET.
    ``reasoning`` is that of the first sample that agrees with the verdict.
    """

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
    """The prompt used when a task supplies none.

    ``{request}`` marks where the request goes and ``{criteria}`` where the
    criteria and the form of the reply go.
    """
    return resources.files("verifier_kit.templates").joinpath("judge-prompt.md").read_text()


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


def _decide(words: Sequence[str]) -> str:
    """MET where more than half the samples say so; otherwise the commoner of the other two verdicts."""
    if words.count(MET) * 2 > len(words):
        return MET
    return CANNOT_ASSESS if words.count(CANNOT_ASSESS) >= words.count(UNMET) else UNMET


def ask(
    criteria: Sequence[Any],
    *,
    files: Sequence[str | os.PathLike[str]],
    model: str,
    request: str | None = None,
    prompt: str | os.PathLike[str] | None = None,
    samples: int = 1,
    guard: bool = True,
    reasoning_effort: str = "medium",
    timeout: int = 300,
    reference: str | None = None,
) -> Judgement:
    """Ask a model whether the files meet each criterion.

    ``criteria`` are sentences, each given the verdict MET, UNMET or
    CANNOT_ASSESS and named ``criterion-1``, ``criterion-2`` and so on, or
    rewardkit ``Criterion`` objects, which keep their own names and formats.
    ``request`` is the text of what the work was asked to do; the default
    prompt needs it. ``prompt`` is a file holding the task's own prompt, with a
    ``{criteria}`` placeholder and, where it shows the request, a ``{request}``
    placeholder; the default prompt is used without it. ``samples`` is odd, and
    each verdict is the majority. ``guard`` also asks whether the work contains
    text addressed to the judge, reported as ``flagged``.

    ``files`` are the submission's: files, or folders whose files are all
    shown. The judge is given copies of the regular files among them, read
    without following a link anywhere in their paths, so that a link the
    submission made can never show the judge a file of the grader's.
    ``reference`` is the grader's own and is passed as it is.
    """
    try:
        from rewardkit.judges import arun_llm
        from rewardkit.models import Criterion, LLMJudge
    except ImportError as exc:
        raise Fault("judging needs the harbor-rewardkit package in the verifier image") from exc
    if samples < 1 or samples % 2 == 0:
        raise ValueError("samples must be odd, so that each verdict has a majority")
    template = Path(prompt).read_text() if prompt is not None else default_prompt()
    if "{criteria}" not in template:
        raise Fault("the judge prompt has no {criteria} placeholder")
    if ("{request}" in template) != (request is not None):
        raise ValueError(
            "the judge prompt shows the request, so pass request"
            if request is None
            else "the judge prompt has no {request} placeholder to show the request"
        )
    if request is not None:
        if not request.strip() or "{criteria}" in request:
            raise ValueError("the request must be nonempty text without a {criteria} placeholder")
        template = template.replace("{request}", request.strip())
    asked = [
        item
        if isinstance(item, Criterion)
        else Criterion(description=str(item), name=f"criterion-{index}", output_format=_Verdicts())
        for index, item in enumerate(criteria, 1)
    ]
    if not asked:
        raise ValueError("give at least one criterion")
    with tempfile.TemporaryDirectory(prefix="verifier-kit-judge-") as shown:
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
        words = [
            MET if score.value >= 0.5 else CANNOT_ASSESS if score.raw == CANNOT_ASSESS else UNMET for score in scores
        ]
        decided = _decide(words)
        chosen = scores[words.index(decided)]
        verdicts.append(
            Verdict(
                name=scores[0].name,
                met=decided == MET,
                cannot_assess=decided == CANNOT_ASSESS,
                reasoning=chosen.reasoning or "",
                votes=tuple(word == MET for word in words),
            )
        )
    flags = [result.guard for result in results if result.guard is not None]
    if any(flag.error for flag in flags):
        raise Fault("the judge returned no verdict on whether the work addressed it")
    warnings = tuple(warning for result in results for warning in result.warnings)
    return Judgement(tuple(verdicts), any(flag.value >= 0.5 for flag in flags), warnings)
