"""grade(): the whole path from a grader function to the files Harbor reads."""

import json
import os
import subprocess
import sys
import textwrap


def run_grader(tmp_path, private, body, *, deadline=None, on_deadline=None):
    verifier = tmp_path / "verifier"
    script = tmp_path / "grader.py"
    script.write_text(
        "from verifier_kit import Session, grade, outcome\n\n\ndef main():\n"
        + textwrap.indent(textwrap.dedent(body), "    ")
        + f"\n\ngrade(main, deadline={deadline!r}, on_deadline={on_deadline!r}, scale='binary')\n"
    )
    settings = tmp_path / "verifier-kit.json"
    settings.write_text(json.dumps({"private_paths": [str(private), str(verifier)]}))
    os.chmod(tmp_path, 0o755)
    env = {**os.environ, "VERIFIER_KIT_REWARD_DIR": str(verifier), "VERIFIER_KIT_CONFIG": str(settings)}
    done = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True, timeout=120)
    files = {path.name: path.read_text() for path in verifier.iterdir()} if verifier.exists() else {}
    for path in verifier.iterdir() if verifier.exists() else ():
        path.unlink()
    return done, files


def test_a_pass_writes_the_reward_and_exits_zero(tmp_path, private):
    done, files = run_grader(
        tmp_path,
        private,
        """
        with Session() as run:
            outcome.check("says hi", run("echo hi", timeout=10).stdout == b"hi\\n")
        outcome.decide()
        """,
    )
    assert done.returncode == 0, done.stderr
    assert files["reward.txt"] == "1\n" and json.loads(files["reward.json"]) == {"reward": 1}
    assert files["test-exit-code.txt"] == "0\n"
    assert json.loads(files["ctrf.json"])["results"]["summary"]["passed"] == 1
    assert os.stat(tmp_path / "verifier").st_mode & 0o777 == 0o700


def test_a_failed_check_scores_zero_and_exits_one(tmp_path, private):
    done, files = run_grader(tmp_path, private, "outcome.check('never', False, 'no')\noutcome.decide()\n")
    assert done.returncode == 1
    assert files["reward.txt"] == "0\n" and json.loads(files["reward-details.json"])["checks"]["failed"] == ["never"]


def test_a_fault_leaves_no_reward_and_exits_two(tmp_path, private):
    done, files = run_grader(tmp_path, private, "raise RuntimeError('grader bug')\n")
    assert done.returncode == 2
    assert "reward.txt" not in files and "reward.json" not in files
    assert json.loads(files["reward-details.json"])["outcome"] == "fault" and files["test-exit-code.txt"] == "2\n"


def test_a_decision_made_inside_a_session_waits_for_it_to_close(tmp_path, private):
    done, files = run_grader(
        tmp_path,
        private,
        """
        with Session() as run:
            run("(setsid sleep 300 &); true", timeout=10)
            outcome.decide(passed=True)
        """,
    )
    assert done.returncode == 0, done.stderr
    assert subprocess.run(["pgrep", "-f", "sleep 300"], capture_output=True).stdout == b""


def test_a_submission_running_at_the_deadline_scores_zero(tmp_path, private):
    done, files = run_grader(
        tmp_path,
        private,
        """
        with Session() as run:
            run("sleep 120", timeout=100)
        outcome.decide(passed=True)
        """,
        deadline=17,
    )
    assert done.returncode == 1, done.stdout + done.stderr
    details = json.loads(files["reward-details.json"])
    assert files["reward.txt"] == "0\n" and "deadline" in details["reason"]


def test_a_service_still_running_at_the_deadline_scores_zero(tmp_path, private):
    """A grader that waits on a slow server through a client of its own is in its own code when the deadline comes."""
    done, files = run_grader(
        tmp_path,
        private,
        """
        import time
        with Session() as session:
            with session.service("sleep 300"):
                time.sleep(60)
        outcome.decide(passed=True)
        """,
        deadline=18,
    )
    assert done.returncode == 1, done.stdout + done.stderr
    details = json.loads(files["reward-details.json"])
    assert files["reward.txt"] == "0\n" and "while the submission was running" in details["reason"]
    assert details["submission_seconds"] > 15


def test_no_time_left_for_the_next_request_is_the_deadline_too(tmp_path, private):
    """The grader's own code used the time up here; the run still ends as the deadline setting says, by default a 0."""
    done, files = run_grader(
        tmp_path,
        private,
        """
        import time
        with Session() as session:
            with session.service("cat", pipe=True) as server:
                time.sleep(3)
                server.request(b"hello", timeout=5)
        outcome.decide(passed=True)
        """,
        deadline=17,
    )
    assert done.returncode == 1, done.stdout + done.stderr
    assert files["reward.txt"] == "0\n" and "deadline" in json.loads(files["reward-details.json"])["reason"]


def test_a_deadline_reached_in_the_graders_own_code_scores_zero_by_default(tmp_path, private):
    done, files = run_grader(tmp_path, private, "import time\ntime.sleep(30)\n", deadline=1)
    assert done.returncode == 1 and files["reward.txt"] == "0\n"
    assert "grader's own code" in json.loads(files["reward-details.json"])["reason"]


def test_a_task_can_have_the_deadline_end_a_run_without_a_reward(tmp_path, private):
    """With on_deadline = "error", as Harbor treats a verifier that runs out of time, whoever was running."""
    done, files = run_grader(tmp_path, private, "import time\ntime.sleep(30)\n", deadline=1, on_deadline="error")
    assert done.returncode == 2 and "reward.txt" not in files
    done, files = run_grader(
        tmp_path,
        private,
        """
        with Session() as run:
            run("sleep 120", timeout=100)
        outcome.decide(passed=True)
        """,
        deadline=17,
        on_deadline="error",
    )
    assert done.returncode == 2 and "reward.txt" not in files, done.stdout + done.stderr
    assert "deadline" in json.loads(files["reward-details.json"])["reason"]


def test_a_broken_boundary_is_a_fault_when_a_session_opens(tmp_path, private):
    script = tmp_path / "grader.py"
    script.write_text(
        "from verifier_kit import Session, grade, outcome\n\n\ndef main():\n    with Session() as run:\n"
        "        run('true', timeout=10)\n    outcome.decide(passed=True)\n\n\ngrade(main, scale='binary')\n"
    )
    verifier = tmp_path / "verifier"
    verifier.mkdir()
    os.chmod(verifier, 0o777)
    env = {**os.environ, "VERIFIER_KIT_REWARD_DIR": str(verifier), "VERIFIER_KIT_CONFIG": str(tmp_path / "none.json")}
    done = subprocess.run(
        ["setpriv", "--reuid=nobody", "--regid=nogroup", "--clear-groups", sys.executable, str(script)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 2 and not (verifier / "reward.txt").exists()
    assert json.loads((verifier / "reward-details.json").read_text())["outcome"] == "fault"


def test_a_grader_that_runs_none_of_the_submissions_code_needs_no_boundary(tmp_path, private):
    done, files = run_grader(tmp_path, private, "outcome.check('reads only', True)\noutcome.decide()\n")
    assert done.returncode == 0 and files["reward.txt"] == "1\n"
    assert "[verifier-kit] PASS reads only" in done.stdout and "1 of 1 checks passed" in done.stdout
    assert not os.path.exists("/run/rewardkit") or os.listdir("/run/rewardkit") == []


def test_every_check_is_printed_for_the_log(tmp_path, private):
    done, _ = run_grader(
        tmp_path,
        private,
        "outcome.check('first', True)\noutcome.check('second', False, 'expected 3\\ngot 4')\noutcome.decide()\n",
    )
    assert (
        "[verifier-kit] PASS first\n[verifier-kit] FAIL second: expected 3\n[verifier-kit] 1 of 2 checks passed"
        in done.stdout
    )
