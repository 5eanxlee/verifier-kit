"""Deciding the outcome of a grading run, and writing it.

This module is the only code that writes the reward. A run ends in one of three
ways:

* a score: 0 or 1, or a number between them for a task with a continuous scale;
* a 0 with its reason recorded, for anything the submission caused;
* no reward at all, for a fault of the grader, which Harbor records as an error.

A grader is a function passed to :func:`grade`. Inside it, record checks with
:func:`check` or :func:`expect` and finish with :func:`decide`, or stop early
with :func:`fail` or :func:`fault`. Nothing is written until the function has
returned and every session it opened has been closed and confirmed empty.
"""

from __future__ import annotations

import json
import math
import os
import signal
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

from verifier_kit._version import __version__
from verifier_kit.errors import DeadlineReached, Fail, Fault

__all__ = [
    "blame",
    "check",
    "decide",
    "expect",
    "fail",
    "fault",
    "grade",
    "metric",
    "note",
    "observations",
    "remaining",
]

EXIT_FULL = 0
EXIT_BELOW = 1
EXIT_FAULT = 2

# Seconds kept back from the deadline for stopping the submission and writing.
_MARGIN = 15.0
_LISTED = 200
_OBSERVED_BYTES = 16 * 2**20
_SHOWN = 120
_PRINTED = 2000


@dataclass
class _Check:
    name: str
    passed: bool
    message: str
    duration: float


@dataclass
class _Run:
    directory: Path
    scale: str = "binary"
    checks: list[_Check] = field(default_factory=list)
    metrics: dict[str, float] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)
    started: float = field(default_factory=time.time)
    deadline_at: float | None = None
    on_deadline: str = "zero"
    submission_seconds: float = 0.0
    running: int = 0
    running_since: float = 0.0
    selfcheck: bool = True


def _default_directory() -> Path:
    return Path(os.environ.get("VERIFIER_KIT_REWARD_DIR", "/logs/verifier"))


_run = _Run(directory=_default_directory())
_charging = threading.Lock()


class _Decision(BaseException):
    def __init__(self, score: float, reason: str) -> None:
        super().__init__(reason)
        self.score = score
        self.reason = reason


class _Deadline(BaseException):
    def __init__(self, running: bool) -> None:
        super().__init__()
        self.running = running


def check(name: str, passed: bool, message: str = "", *, duration: float = 0.0) -> bool:
    """Record one check's verdict for the report and return it.

    ``duration`` is seconds, for the report only. A value that is not a finite,
    non-negative number is recorded as 0, since it may come from a report the
    submission wrote.
    """
    _run.checks.append(_Check(str(name), bool(passed), str(message), _seconds(duration)))
    return bool(passed)


def _seconds(value: Any) -> float:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return 0.0
    return seconds if math.isfinite(seconds) and seconds >= 0 else 0.0


def expect(
    results: Mapping[str, bool],
    expected: Iterable[str],
    *,
    messages: Mapping[str, str] | None = None,
    durations: Mapping[str, float] | None = None,
) -> bool:
    """Record one check per expected name and say whether all of them passed.

    A name with no result is recorded as not run and counts as failed, so a
    test that never ran cannot pass by being absent. Results under other names
    are listed in the details and decide nothing. ``messages`` and ``durations``
    add a test's output and its time in seconds to its check.
    """
    names = list(expected)
    if not names:
        raise Fault("expect() was given no expected names")
    messages, durations = messages or {}, durations or {}
    passed = True
    for name in names:
        if name in results:
            ran = check(name, bool(results[name]), messages.get(name, ""), duration=durations.get(name, 0.0))
            passed = ran and passed
        else:
            check(name, False, messages.get(name, "did not run"))
            passed = False
    extra = sorted(set(results) - set(names))
    if extra:
        note(unexpected_results=extra[:_LISTED], unexpected_result_count=len(extra))
    return passed


def observations(
    name: str,
    output: str | bytes,
    expected: Sequence[str],
    *,
    marker: str | None = None,
    max_bytes: int = _OBSERVED_BYTES,
) -> bool:
    """Record one check: are the lines a run reported exactly the lines the grader expected?

    Use it where a check has to run in the same process as the submission, as
    a test harness linked or imported with it does. A verdict printed from
    there is the submission's own word. So the harness prints only what it
    observed, one observation a line, and the grader, which alone holds
    ``expected``, compares.

    ``output`` is what the run wrote, usually ``Result.stdout``. With
    ``marker``, only the lines that start with it are observations, taken
    without it, and the run's other output counts neither way. The comparison
    is exact, in order and complete: a missing, an extra or a changed line
    fails, and nothing is trimmed but one final line break. A grader for which
    the order does not matter sorts both sides first. An observation that is
    not UTF-8 fails as any wrong line does, and so does output over
    ``max_bytes``.

    A failed check's message gives the first difference only: the number of
    the line, and a short form of what was expected there and of what came.
    """
    if isinstance(expected, (str, bytes)) or not all(isinstance(line, str) and "\n" not in line for line in expected):
        raise Fault("observations() takes the expected lines as a list of strings without line breaks")
    if marker is not None and (not isinstance(marker, str) or "\n" in marker):
        raise Fault("the marker of observations() is a string without a line break")
    wanted = list(expected)
    data = output.encode("utf-8", "surrogatepass") if isinstance(output, str) else bytes(output)
    if len(data) > max_bytes:
        return check(name, False, f"the output is {len(data)} bytes, over the limit of {max_bytes}")
    lines = data.split(b"\n")
    if lines[-1] == b"":
        lines.pop()
    if marker is not None:
        prefix = marker.encode()
        lines = [line[len(prefix) :] for line in lines if line.startswith(prefix)]
    for number, line in enumerate(lines[: len(wanted) + 1], 1):
        if number > len(wanted):
            return check(name, False, f"line {number}: expected no further line, got {_shown(line)}")
        try:
            came: str | None = line.decode("utf-8")
        except UnicodeDecodeError:
            came = None
        if came != wanted[number - 1]:
            return check(name, False, f"line {number}: expected {_shown(wanted[number - 1])}, got {_shown(line)}")
    if len(lines) < len(wanted):
        missing = _shown(wanted[len(lines)])
        return check(name, False, f"line {len(lines) + 1}: expected {missing}, got no line; {len(lines)} came")
    return check(name, True)


def _shown(line: str | bytes) -> str:
    """One line in a form short and plain enough for a message."""
    text = line if isinstance(line, str) else line.decode("utf-8", "backslashreplace")
    return repr(text[:_SHOWN]) + (f" and {len(text) - _SHOWN} more characters" if len(text) > _SHOWN else "")


def metric(name: str, value: float) -> None:
    """Add a named number to ``reward.json`` beside the reward."""
    if name == "reward":
        raise ValueError("the reward is set by decide(), not by metric()")
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"metric {name!r} must be a finite number, got {value!r}")
    _run.metrics[str(name)] = value


def note(**details: Any) -> None:
    """Add entries to ``reward-details.json``; they never affect the reward."""
    _run.details.update(details)


def fail(reason: str, **details: Any) -> NoReturn:
    """End the run as a 0 because of something the submission did."""
    raise Fail(reason, **details)


def fault(reason: str) -> NoReturn:
    """End the run without a reward because the grader could not finish."""
    raise Fault(reason)


def decide(*, passed: bool | None = None, score: float | None = None, reason: str = "") -> NoReturn:
    """End the run with a score.

    Give ``passed`` for a pass or fail, or ``score`` for a number from 0 to 1.
    With neither, the run passes when at least one check was recorded and every
    recorded check passed.
    """
    if passed is not None and score is not None:
        raise ValueError("give passed or score, not both")
    if score is None:
        if passed is None:
            if not _run.checks:
                raise Fault("decide() was called with no checks recorded")
            passed = all(item.passed for item in _run.checks)
        score = 1.0 if passed else 0.0
    if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score):
        raise Fault(f"the score must be a finite number, got {score!r}")
    if not 0.0 <= score <= 1.0:
        raise Fault(f"the score must lie between 0 and 1, got {score!r}")
    raise _Decision(float(score), reason)


@contextmanager
def blame(reason: str) -> Iterator[None]:
    """Treat any error raised inside the block as the submission's doing.

    Use it around code that reads what the submission produced, so that a
    malformed output ends the run as a 0 with ``reason`` and not as a fault::

        with outcome.blame("the report is not valid JSON"):
            report = json.loads(result.stdout)
    """
    try:
        yield
    except (Fail, Fault):
        raise
    except Exception as exc:
        if isinstance(exc, _worker_errors()[1]):
            raise
        raise Fail(reason, error=f"{type(exc).__name__}: {exc}"[:2000]) from exc


def remaining() -> float | None:
    """Seconds the submission may still run before the deadline, or None without one."""
    if _run.deadline_at is None:
        return None
    return max(0.0, _run.deadline_at - time.monotonic() - _MARGIN)


def _began() -> None:
    """Code of the submission starts running: a command, a worker or a service."""
    with _charging:
        if _run.running == 0:
            _run.running_since = time.monotonic()
        _run.running += 1


def _ended() -> None:
    with _charging:
        _run.running -= 1
        if _run.running == 0:
            _run.submission_seconds += time.monotonic() - _run.running_since


def _submission_seconds() -> float:
    """How long any code of the submission has been running, a service still running included."""
    with _charging:
        live = time.monotonic() - _run.running_since if _run.running > 0 else 0.0
        return _run.submission_seconds + live


def grade(
    main: Callable[[], Any],
    *,
    deadline: float | None = None,
    on_deadline: str | None = None,
    scale: str | None = None,
    selfcheck: bool = True,
) -> NoReturn:
    """Run a grader function, write its outcome and exit.

    ``deadline`` is the number of seconds within which an outcome must be
    written; set it below the verifier's own timeout. It defaults to the task's
    ``deadline_sec`` setting. ``on_deadline`` says how a run that reaches it
    ends: ``"zero"``, as a 0, or ``"error"``, without a reward. It defaults to
    the task's ``on_deadline`` setting, which is ``"zero"``. ``scale`` is
    ``"binary"`` or ``"continuous"`` and defaults to the task's configuration. ``selfcheck`` verifies the boundary when the first
    session opens, before any of the submission's code runs.

    The exit status is 0 for a reward of 1, 1 for a lower reward and 2 for a
    fault, and is also written to ``test-exit-code.txt``.
    """
    sys.stdout.flush()
    code = _grade(main, deadline=deadline, on_deadline=on_deadline, scale=scale, selfcheck=selfcheck)
    sys.stdout.flush()
    sys.stderr.flush()
    sys.exit(code)


def _grade(
    main: Callable[[], Any],
    *,
    deadline: float | None,
    scale: str | None,
    selfcheck: bool,
    on_deadline: str | None = None,
) -> int:
    reward: float | None = None
    reason = ""
    problem: str | None = None
    trace = ""
    try:
        try:
            _begin(deadline, scale, selfcheck, on_deadline)
            main()
            if not _run.checks:
                raise Fault("the grader returned without deciding")
            decide()
        finally:
            _disarm()
            _close_sessions()
    except _Decision as decision:
        reward, reason = decision.score, decision.reason
    except Fail as failure:
        if isinstance(failure, DeadlineReached) and _run.on_deadline == "error":
            problem = failure.reason
        else:
            reward, reason = 0.0, failure.reason
        if failure.details:
            note(failure=failure.details)
    except _Deadline as late:
        where = "while the submission was running" if late.running else "in the grader's own code"
        if _run.on_deadline == "error":
            problem = f"the grading deadline was reached {where}"
        else:
            reward, reason = 0.0, f"the grading deadline was reached {where}"
    except Fault as error:
        problem = str(error) or type(error).__name__
        trace = traceback.format_exc()
    except SystemExit as exit_:
        problem = f"the grader exited with status {exit_.code!r} before deciding"
    except BaseException as error:
        submission_error, boundary_error = _worker_errors()
        if isinstance(error, submission_error):
            reward, reason = 0.0, str(error).splitlines()[0] if str(error) else "the worker failed"
        else:
            kind = "the boundary failed" if isinstance(error, boundary_error) else "the grader raised"
            problem = f"{kind}: {type(error).__name__}: {error}"
            trace = traceback.format_exc()
    try:
        return _write(reward, reason, problem, trace)
    except Exception:
        traceback.print_exc()
        _remove_rewards()
        return EXIT_FAULT


def _worker_errors() -> tuple[tuple[type, ...], tuple[type, ...]]:
    try:
        from verifier_kit.worker import WorkerError, WorkerSetupError
    except Exception:
        return (), ()
    return (WorkerError,), (WorkerSetupError,)


def _begin(deadline: float | None, scale: str | None, selfcheck: bool, on_deadline: str | None = None) -> None:
    global _run
    _run = _Run(directory=_default_directory())
    if scale is None or deadline is None or on_deadline is None:
        from verifier_kit import config

        settings = config.load(required=False)
        scale = scale or settings.scale
        deadline = deadline if deadline is not None else settings.deadline_sec
        on_deadline = on_deadline or settings.on_deadline
    if scale not in ("binary", "continuous"):
        raise Fault(f"the scale must be 'binary' or 'continuous', got {scale!r}")
    if on_deadline not in ("zero", "error"):
        raise Fault(f"on_deadline must be 'zero' or 'error', got {on_deadline!r}")
    _run.scale = scale
    _run.on_deadline = on_deadline
    try:
        _run.directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise Fault(f"cannot create {_run.directory}: {exc}") from exc
    _remove_rewards()
    if sys.platform == "linux" and os.geteuid() == 0:
        from verifier_kit._vendor.rewardkit import sandbox

        try:
            sandbox._secure_directory(_run.directory, 0o700)
        except (OSError, ValueError) as exc:
            raise Fault(f"cannot close {_run.directory} to other users: {exc}") from exc
    if deadline is not None and (not math.isfinite(deadline) or deadline <= 0):
        raise Fault(f"the deadline must be a positive number of seconds, got {deadline!r}")
    _run.selfcheck = selfcheck
    session = sys.modules.get("verifier_kit.session")
    if session is not None:
        session._checked = False
    if deadline is not None:
        _run.deadline_at = time.monotonic() + deadline
        signal.signal(signal.SIGALRM, _on_deadline)
        signal.setitimer(signal.ITIMER_REAL, deadline)


def _on_deadline(signum: int, frame: Any) -> None:
    # Read without the lock, which the interrupted code may hold.
    raise _Deadline(_run.running > 0)


def _disarm() -> None:
    if _run.deadline_at is not None:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        _run.deadline_at = None


def _close_sessions() -> None:
    module = sys.modules.get("verifier_kit.session")
    if module is not None:
        module._close_all()


def _remove_rewards() -> None:
    for name in ("reward.txt", "reward.json"):
        try:
            (_run.directory / name).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            traceback.print_exc()


def _write(reward: float | None, reason: str, problem: str | None, trace: str) -> int:
    if problem is None and reward is None:
        problem = "the grader ended without an outcome"
    if problem is None and _run.scale == "binary" and reward not in (0.0, 1.0):
        problem = f"a binary task was given the score {reward!r}"
    passed = [item for item in _run.checks if item.passed]
    failed = [item.name for item in _run.checks if not item.passed]
    details: dict[str, Any] = {
        **_run.details,
        "verifier-kit": __version__,
        "outcome": "fault" if problem is not None else "score",
        "reason": problem if problem is not None else reason,
        "checks": {"recorded": len(_run.checks), "passed": len(passed), "failed": failed[:_LISTED]},
        "seconds": round(time.time() - _run.started, 3),
        "submission_seconds": round(_submission_seconds(), 3),
    }
    stopped = time.time()
    _dump("ctrf.json", _ctrf(stopped))
    for item in _run.checks[:_PRINTED]:
        first = item.message.strip().splitlines()[0][:200] if item.message.strip() else ""
        print(
            f"[verifier-kit] {'PASS' if item.passed else 'FAIL'} {item.name}"
            + (f": {first}" if first and not item.passed else "")
        )
    if len(_run.checks) > _PRINTED:
        print(f"[verifier-kit] ... {len(_run.checks) - _PRINTED} more checks are in ctrf.json")
    print(f"[verifier-kit] {len(passed)} of {len(_run.checks)} checks passed")
    if problem is not None:
        _remove_rewards()
        if trace:
            details["traceback"] = trace[-8000:]
        _dump("reward-details.json", details)
        _put("test-exit-code.txt", f"{EXIT_FAULT}\n")
        print(f"[verifier-kit] fault, no reward: {problem}")
        if trace:
            print(trace, file=sys.stderr)
        return EXIT_FAULT
    assert reward is not None
    value: float | int = int(reward) if _run.scale == "binary" else reward
    details["reward"] = value
    code = EXIT_FULL if reward == 1.0 else EXIT_BELOW
    _dump("reward-details.json", details)
    _put("test-exit-code.txt", f"{code}\n")
    _dump("reward.json", {"reward": value, **_run.metrics})
    _put("reward.txt", f"{value}\n")
    print(f"[verifier-kit] reward {value}" + (f": {reason}" if reason else ""))
    return code


def _ctrf(stopped: float) -> dict[str, Any]:
    tests = []
    for item in _run.checks:
        entry: dict[str, Any] = {
            "name": item.name,
            "status": "passed" if item.passed else "failed",
            "duration": int(item.duration * 1000),
        }
        if item.message:
            entry["message"] = item.message[-6000:]
        tests.append(entry)
    passed = sum(1 for item in _run.checks if item.passed)
    return {
        "reportFormat": "CTRF",
        "specVersion": "0.0.0",
        "results": {
            "tool": {"name": "verifier-kit", "version": __version__},
            "summary": {
                "tests": len(tests),
                "passed": passed,
                "failed": len(tests) - passed,
                "pending": 0,
                "skipped": 0,
                "other": 0,
                "start": int(_run.started * 1000),
                "stop": int(stopped * 1000),
            },
            "tests": tests,
        },
    }


def _dump(name: str, value: Any) -> None:
    _put(name, json.dumps(_plain(value), indent=2, sort_keys=False) + "\n")


def _plain(value: Any) -> Any:
    """The value as JSON can hold it, so that no note or message can stop the outcome from being written."""
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_plain(item) for item in value]
    if isinstance(value, bool) or value is None or isinstance(value, (str, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return str(value)


def _put(name: str, text: str) -> None:
    target = _run.directory / name
    partial = _run.directory / f".{name}.partial"
    partial.write_text(text)
    os.replace(partial, target)
