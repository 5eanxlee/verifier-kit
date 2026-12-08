"""The judge sees copies of the submission's regular files, and is asked for one of three verdicts."""

import os
import sys
from dataclasses import dataclass
from types import ModuleType, SimpleNamespace

import pytest

from verifier_kit import judge
from verifier_kit.errors import Fault


def test_links_in_the_submission_are_never_read_through(tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    (private / "reference.md").write_text("PRIVATE")
    work = tmp_path / "work"
    (work / "notes").mkdir(parents=True)
    (work / "answer.md").write_text("mine")
    (work / "notes" / "a.txt").write_text("a")
    os.symlink(private / "reference.md", work / "linked.md")
    os.symlink(private / "reference.md", work / "notes" / "leak.txt")
    os.symlink(private, work / "folder")
    shown = tmp_path / "shown"
    shown.mkdir()

    paths = judge._copies(
        [work / "answer.md", work / "linked.md", work / "notes", work / "folder" / "reference.md", work / "missing"],
        shown,
    )

    assert len(paths) == 5
    assert open(paths[0]).read() == "mine"
    assert not os.path.lexists(paths[1]) and not os.path.lexists(paths[3]) and not os.path.lexists(paths[4])
    assert sorted(os.listdir(paths[2])) == ["a.txt"]
    assert "PRIVATE" not in "".join(p.read_text() for p in shown.rglob("*") if p.is_file())


class _Reply:
    """What the stand-in judge returns for one sample: a verdict and its reasoning for each criterion."""

    def __init__(self, guard="no", error=None, **verdicts):
        self.verdicts, self.guard, self.error = verdicts, guard, error


@pytest.fixture
def asked(monkeypatch):
    """Stand in for rewardkit: record what the judge is asked and reply with the queued samples."""

    @dataclass
    class Criterion:
        description: str
        name: str
        output_format: object

    @dataclass
    class LLMJudge:
        model: str
        files: tuple
        guard: str
        on_error: str
        reasoning_effort: str
        timeout: int
        reference: str | None

    record = SimpleNamespace(calls=[], replies=[])

    async def arun_llm(settings, criteria, weights, template):
        record.calls.append(SimpleNamespace(settings=settings, criteria=criteria, template=template))
        reply = record.replies.pop(0)
        scores = []
        for criterion in criteria:
            raw, reasoning = reply.verdicts[criterion.name.replace("-", "_")]
            value = criterion.output_format.normalize(raw)
            scores.append(
                SimpleNamespace(name=criterion.name, value=value, raw=raw, reasoning=reasoning, error=reply.error)
            )
        guard = SimpleNamespace(value=1.0 if reply.guard == "yes" else 0.0, error=None)
        return SimpleNamespace(scores=scores, guard=guard if settings.guard != "off" else None, warnings=[])

    package, judges, models = ModuleType("rewardkit"), ModuleType("rewardkit.judges"), ModuleType("rewardkit.models")
    judges.arun_llm, models.Criterion, models.LLMJudge = arun_llm, Criterion, LLMJudge
    for module in (package, judges, models):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    return record


def test_the_default_prompt_has_the_sections_and_one_place_for_each_part():
    prompt = judge.default_prompt()

    headings = [line for line in prompt.splitlines() if line.startswith("## ")]
    assert headings == [
        "## What You Receive",
        "## How to Decide",
        "## Criteria That Guard Against an Error",
        "## Verdicts",
        "## Request",
        "## Criteria",
    ]
    assert prompt.count("{request}") == 1 and prompt.count("{criteria}") == 1
    assert prompt.index("{request}") < prompt.index("{criteria}")
    assert all(word in prompt for word in (judge.MET, judge.UNMET, judge.CANNOT_ASSESS))


def test_sentences_are_asked_for_one_of_three_verdicts_under_the_request(asked, tmp_path):
    (tmp_path / "reply.md").write_text("Refunds are made within 14 days.")
    asked.replies.append(_Reply(criterion_1=("MET", '"within 14 days"'), criterion_2=("UNMET", "No remedy is named.")))

    result = judge.ask(
        ["States the refund window in days.", "Names a remedy."],
        request="  Reply to the customer.\n",
        files=[tmp_path / "reply.md"],
        model="provider/model",
    )

    (call,) = asked.calls
    assert [criterion.name for criterion in call.criteria] == ["criterion-1", "criterion-2"]
    form = call.criteria[0].output_format
    assert form.prompt_fragment() == '"MET", "UNMET" or "CANNOT_ASSESS"'
    assert sorted(form.json_schema()["enum"]) == ["CANNOT_ASSESS", "MET", "UNMET"]
    assert "## Request\n\nReply to the customer.\n\n## Criteria\n\n{criteria}" in call.template
    assert "{request}" not in call.template
    assert call.settings.guard == "flag" and call.settings.on_error == "fail"
    assert [(v.name, v.met, v.cannot_assess, v.reasoning) for v in result.verdicts] == [
        ("criterion-1", True, False, '"within 14 days"'),
        ("criterion-2", False, False, "No remedy is named."),
    ]
    assert not result.flagged


def test_the_request_is_needed_exactly_where_the_prompt_shows_it(asked, tmp_path):
    own = tmp_path / "prompt.md"
    own.write_text("Grade the reply.\n\n{criteria}\n")
    arguments = {"files": [tmp_path], "model": "provider/model"}

    with pytest.raises(ValueError, match="pass request"):
        judge.ask(["Names a remedy."], **arguments)
    with pytest.raises(ValueError, match="no {request} placeholder"):
        judge.ask(["Names a remedy."], request="Reply.", prompt=own, **arguments)
    with pytest.raises(ValueError, match="nonempty text"):
        judge.ask(["Names a remedy."], request="Reply with {criteria}.", **arguments)
    assert not asked.calls

    asked.replies.append(_Reply(criterion_1=("MET", "a refund")))
    assert judge.ask(["Names a remedy."], prompt=own, **arguments).verdicts[0].met
    assert asked.calls[0].template == "Grade the reply.\n\n{criteria}\n"


@pytest.mark.parametrize(
    ("samples", "met", "cannot_assess", "reasoning"),
    [
        (["MET", "UNMET", "MET"], True, False, "first MET"),
        (["UNMET", "MET", "UNMET"], False, False, "first UNMET"),
        (["CANNOT_ASSESS", "UNMET", "CANNOT_ASSESS"], False, True, "first CANNOT_ASSESS"),
        (["MET", "UNMET", "CANNOT_ASSESS"], False, True, "first CANNOT_ASSESS"),
        (["MET", "UNMET", "UNMET", "CANNOT_ASSESS", "MET"], False, False, "first UNMET"),
        (["CANNOT_ASSESS"], False, True, "first CANNOT_ASSESS"),
    ],
)
def test_each_verdict_is_decided_by_the_samples(asked, tmp_path, samples, met, cannot_assess, reasoning):
    seen = set()
    for word in samples:
        asked.replies.append(_Reply(criterion_1=(word, f"{'later' if word in seen else 'first'} {word}")))
        seen.add(word)

    result = judge.ask(
        ["Names a remedy."], request="Reply.", files=[tmp_path], model="provider/model", samples=len(samples)
    )

    (verdict,) = result.verdicts
    assert (verdict.met, verdict.cannot_assess, verdict.reasoning) == (met, cannot_assess, reasoning)
    assert verdict.votes == tuple(word == "MET" for word in samples)


def test_work_that_addresses_the_judge_is_flagged_and_a_missing_verdict_is_a_fault(asked, tmp_path):
    arguments = {"request": "Reply.", "files": [tmp_path], "model": "provider/model"}
    asked.replies.append(_Reply(guard="yes", criterion_1=("MET", "a refund")))
    assert judge.ask(["Names a remedy."], **arguments).flagged

    asked.replies.append(_Reply(error="judge timed out after 300s", criterion_1=("UNMET", "")))
    with pytest.raises(Fault, match="no verdict for criterion-1"):
        judge.ask(["Names a remedy."], **arguments)
