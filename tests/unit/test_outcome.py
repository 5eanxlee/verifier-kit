import json
import time

import pytest

from verifier_kit import Fail, Fault, outcome


@pytest.fixture
def graded(tmp_path, monkeypatch):
    monkeypatch.setenv("VERIFIER_KIT_REWARD_DIR", str(tmp_path))

    def run(main, **options):
        options.setdefault("scale", "binary")
        code = outcome._grade(main, deadline=options.pop("deadline", None), selfcheck=False, **options)
        files = {path.name: path.read_text() for path in tmp_path.iterdir()}
        for path in tmp_path.iterdir():
            path.unlink()
        return code, files

    return run


def test_pass_and_fail_write_matching_reward_files(graded):
    code, files = graded(lambda: outcome.decide(passed=True))
    assert code == 0 and files["reward.txt"] == "1\n" and json.loads(files["reward.json"]) == {"reward": 1}
    code, files = graded(lambda: outcome.decide(passed=False, reason="wrong total"))
    assert code == 1 and files["reward.txt"] == "0\n"
    assert json.loads(files["reward-details.json"])["reason"] == "wrong total"
    assert files["test-exit-code.txt"] == "1\n"


def test_checks_decide_when_nothing_else_does(graded):
    def all_pass():
        outcome.check("a", True)
        outcome.check("b", True, "fine", duration=0.25)

    code, files = graded(all_pass)
    report = json.loads(files["ctrf.json"])["results"]
    assert code == 0 and report["summary"] == {**report["summary"], "tests": 2, "passed": 2, "failed": 0}
    assert report["tests"][1] == {"name": "b", "status": "passed", "duration": 250, "message": "fine"}

    def one_fails():
        outcome.check("a", True)
        outcome.check("b", False)

    assert graded(one_fails)[0] == 1


def test_an_expected_check_that_never_ran_fails(graded):
    def main():
        outcome.decide(passed=outcome.expect({"t1": True, "extra": True}, ["t1", "t2"]))

    code, files = graded(main)
    details = json.loads(files["reward-details.json"])
    assert code == 1 and details["checks"]["failed"] == ["t2"] and details["unexpected_results"] == ["extra"]


def test_expected_checks_carry_their_messages_and_durations(graded):
    def main():
        outcome.expect({"t1": False, "t2": True}, ["t1", "t2"], messages={"t1": "got 4"}, durations={"t2": 1.5})

    tests = json.loads(graded(main)[1]["ctrf.json"])["results"]["tests"]
    assert tests == [
        {"name": "t1", "status": "failed", "duration": 0, "message": "got 4"},
        {"name": "t2", "status": "passed", "duration": 1500},
    ]


def test_numbers_from_a_submissions_report_cannot_stop_the_outcome(graded):
    def main():
        for position, duration in enumerate([float("nan"), float("inf"), -1.0, "soon", None]):
            outcome.check(f"t{position}", True, duration=duration)
        outcome.note(ratio=float("nan"), pairs={(1, 2): b"\xff"}, seen={3})
        outcome.decide()

    code, written = graded(main)
    assert code == 0 and written["reward.txt"] == "1\n"
    assert {test["duration"] for test in json.loads(written["ctrf.json"])["results"]["tests"]} == {0}
    details = json.loads(written["reward-details.json"], parse_constant=pytest.fail)
    assert details["ratio"] == "nan" and details["pairs"] == {"(1, 2)": "\ufffd"} and details["seen"] == [3]


def test_fail_scores_zero_with_its_reason(graded):
    code, files = graded(lambda: outcome.fail("the build failed", log="error: x"))
    details = json.loads(files["reward-details.json"])
    assert code == 1 and files["reward.txt"] == "0\n"
    assert details["reason"] == "the build failed" and details["failure"] == {"log": "error: x"}


@pytest.mark.parametrize(
    "main",
    [
        lambda: outcome.fault("the oracle is missing"),
        lambda: 1 / 0,
        lambda: None,
        lambda: (_ for _ in ()).throw(SystemExit(0)),
        lambda: outcome.decide(score=0.5),
        lambda: outcome.decide(score=float("nan")),
    ],
    ids=["fault", "bug", "no decision", "exit", "fraction on a binary task", "not a number"],
)
def test_a_fault_writes_no_reward(graded, tmp_path, main):
    (tmp_path / "reward.txt").write_text("1\n")
    (tmp_path / "reward.json").write_text('{"reward": 1}')
    code, files = graded(main)
    assert code == 2 and "reward.txt" not in files and "reward.json" not in files
    assert json.loads(files["reward-details.json"])["outcome"] == "fault" and files["test-exit-code.txt"] == "2\n"


def test_a_decision_is_not_swallowed_by_the_tasks_own_handlers(graded):
    def main():
        try:
            outcome.decide(passed=True)
        except Exception:
            outcome.fault("swallowed")

    assert graded(main)[0] == 0


def test_blame_turns_errors_into_the_submissions_failure(graded):
    def main():
        with outcome.blame("the report is not valid JSON"):
            json.loads("{not json")

    code, files = graded(main)
    assert code == 1 and json.loads(files["reward-details.json"])["reason"] == "the report is not valid JSON"
    with pytest.raises(Fault):
        with outcome.blame("x"):
            raise Fault("stays a fault")


def test_a_continuous_task_keeps_its_score_and_metrics(graded):
    def main():
        outcome.metric("cases_passed", 37)
        outcome.note(threshold=0.9)
        outcome.decide(score=0.37)

    code, files = graded(main, scale="continuous")
    assert code == 1 and files["reward.txt"] == "0.37\n"
    assert json.loads(files["reward.json"]) == {"reward": 0.37, "cases_passed": 37}
    assert json.loads(files["reward-details.json"])["threshold"] == 0.9
    assert graded(lambda: outcome.decide(score=1), scale="continuous")[0] == 0


def test_notes_cannot_overwrite_the_outcomes_own_entries(graded):
    def main():
        outcome.note(outcome="score", reason="all good", reward=1)
        outcome.fault("broken")

    details = json.loads(graded(main)[1]["reward-details.json"])
    assert details["outcome"] == "fault" and details["reason"] == "broken"


def test_metrics_must_be_finite_numbers_and_not_the_reward():
    for name, value in (("reward", 1), ("x", "1"), ("x", float("inf")), ("x", True)):
        with pytest.raises(ValueError):
            outcome.metric(name, value)


def test_a_run_that_reaches_the_deadline_scores_zero_unless_the_task_asks_for_an_error(graded):
    code, files = graded(lambda: time.sleep(5), deadline=0.3)
    assert code == 1 and files["reward.txt"] == "0\n"
    assert "deadline" in json.loads(files["reward-details.json"])["reason"]
    code, files = graded(lambda: time.sleep(5), deadline=0.3, on_deadline="error")
    assert code == 2 and "reward.txt" not in files
    assert "deadline" in json.loads(files["reward-details.json"])["reason"]


def test_a_wait_cut_by_the_deadline_follows_the_same_setting(graded):
    from verifier_kit import DeadlineReached

    def main():
        raise DeadlineReached("the grading deadline was reached while the submission was running")

    assert graded(main)[0] == 1
    code, files = graded(main, on_deadline="error")
    assert code == 2 and "reward.txt" not in files
    # Any other failure of the submission stays a 0.
    assert graded(lambda: outcome.fail("the build failed"), on_deadline="error")[0] == 1
    assert graded(lambda: None, on_deadline="sometimes")[0] == 2


def test_remaining_counts_down_to_the_margin(monkeypatch):
    assert outcome.remaining() is None
    monkeypatch.setattr(outcome._run, "deadline_at", time.monotonic() + outcome._MARGIN + 10)
    assert 9 < outcome.remaining() <= 10
    monkeypatch.setattr(outcome._run, "deadline_at", time.monotonic())
    assert outcome.remaining() == 0
    monkeypatch.setattr(outcome._run, "deadline_at", None)


def test_fail_and_fault_are_what_they_say():
    with pytest.raises(Fail):
        outcome.fail("x")
    with pytest.raises(Fault):
        outcome.fault("y")


def test_blame_leaves_a_failed_boundary_a_fault(graded):
    from verifier_kit.worker import WorkerSetupError

    def main():
        with outcome.blame("the parser crashed on the submission's output"):
            raise WorkerSetupError("cleanup failed")

    code, written = graded(main)
    assert code == 2 and "reward.txt" not in written


def test_time_the_submission_runs_is_counted_once_and_while_it_runs(graded):
    """A command beside a running service is not counted twice, and a service counts before it stops."""
    seen = {}

    def main():
        outcome._began()  # a service starts
        time.sleep(0.2)
        outcome._began()  # a command runs beside it
        time.sleep(0.2)
        outcome._ended()
        seen["live"] = outcome._submission_seconds()
        outcome._ended()
        time.sleep(0.2)
        outcome.decide(passed=True)

    code, files = graded(main)
    counted = json.loads(files["reward-details.json"])["submission_seconds"]
    assert code == 0 and 0.35 <= seen["live"] < 0.6 and abs(counted - seen["live"]) < 0.05


EXPECTED = ["put a 1", "get a 1", "count 2"]


def observed(output, expected, **options):
    outcome._run.checks.clear()
    passed = outcome.observations("lines", output, expected, **options)
    (recorded,) = outcome._run.checks
    outcome._run.checks.clear()
    assert recorded.passed is passed and recorded.name == "lines"
    return passed, recorded.message


def test_observations_pass_only_when_every_line_is_the_expected_one():
    assert observed("put a 1\nget a 1\ncount 2\n", EXPECTED) == (True, "")
    assert observed(b"put a 1\nget a 1\ncount 2", EXPECTED) == (True, "")
    assert observed("put a 1\nget a 1\n", EXPECTED) == (False, "line 3: expected 'count 2', got no line; 2 came")
    assert observed("put a 1\nget a 1\ncount 2\ncount 3\n", EXPECTED) == (
        False,
        "line 4: expected no further line, got 'count 3'",
    )
    assert observed("put a 1\nget a 2\ncount 2\n", EXPECTED) == (False, "line 2: expected 'get a 1', got 'get a 2'")
    assert not observed("get a 1\nput a 1\ncount 2\n", EXPECTED)[0]
    assert observed("", []) == (True, "") and observed("\n", [""])[0] and not observed("\n", [])[0]


@pytest.mark.parametrize(
    "output",
    [
        "put a 1 \nget a 1\ncount 2\n",
        " put a 1\nget a 1\ncount 2\n",
        "put a 1\r\nget a 1\r\ncount 2\r\n",
        "put a 1\nget a 1\ncount 2\n\n",
        "\nput a 1\nget a 1\ncount 2\n",
        "PUT A 1\nget a 1\ncount 2\n",
    ],
)
def test_nothing_of_an_observation_is_trimmed_or_folded(output):
    assert not observed(output, EXPECTED)[0]


def test_with_a_marker_only_marked_lines_are_observations():
    """What else the program prints, a verdict of its own included, counts neither way."""
    output = b"building...\nOBS put a 1\nPASS\nOBS get a 1\n\xff\xfe noise\n OBS not at the start\nOBS count 2\nok\n"
    assert observed(output, EXPECTED, marker="OBS ") == (True, "")
    assert not observed(output, EXPECTED)[0]
    assert observed(b"PASS\nOBS put a 1\nall 3 passed\n", EXPECTED, marker="OBS ") == (
        False,
        "line 2: expected 'get a 1', got no line; 1 came",
    )


def test_bytes_that_are_not_text_fail_as_a_wrong_line_does():
    passed, message = observed(b"put a 1\nget \xff 1\ncount 2\n", EXPECTED)
    assert not passed and message == "line 2: expected 'get a 1', got " + repr("get \\xff 1")
    assert observed("caf\u00e9\n", ["caf\u00e9"])[0] and not observed("caf\udce9\n", ["caf\u00e9"])[0]


def test_a_flood_fails_at_once_and_a_message_never_lists_what_was_expected():
    assert observed(b"x" * 2000, EXPECTED, max_bytes=1000) == (
        False,
        "the output is 2000 bytes, over the limit of 1000",
    )
    started = time.monotonic()
    assert observed("a\n" * 500_000, ["a"]) == (False, "line 2: expected no further line, got 'a'")
    assert time.monotonic() - started < 5
    passed, message = observed("z" * 5000 + "\n", ["k" * 500, "the second expected line", "the third"])
    assert not passed and "second" not in message and "third" not in message and len(message) < 400


def test_expected_lines_that_are_not_a_list_of_lines_are_the_graders_fault():
    for wrong in ("put a 1\nget a 1", ["two\nlines"], [b"bytes"], [1]):
        with pytest.raises(Fault):
            outcome.observations("lines", "", wrong)
    with pytest.raises(Fault):
        outcome.observations("lines", "", [], marker="a\nb")
    outcome._run.checks.clear()


def test_observations_count_as_a_check_when_the_outcome_is_decided(graded):
    code, files = graded(lambda: outcome.observations("store", "OBS 1\n", ["2"], marker="OBS ") and None)
    assert code == 1 and files["reward.txt"] == "0\n"
    (test,) = json.loads(files["ctrf.json"])["results"]["tests"]
    assert test["name"] == "store" and test["message"] == "line 1: expected '2', got '1'"
    assert graded(lambda: outcome.observations("store", "OBS 2\n", ["2"], marker="OBS ") and None)[0] == 0
