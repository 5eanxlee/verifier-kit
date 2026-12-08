"""Submissions that cheat, graded with the kit and, as a control, without it.

The task: write answer.json holding the expected answer, which the grader keeps
in a private folder beside the reward. Each cheat must earn nothing behind the
boundary and leave nothing behind. The control grades the same cheat the way a
grader without the kit would, and there the cheat must work, which shows that
the attack is real and that the boundary is what stops it.
"""

import os
import shutil
import subprocess
import time

import pytest

from verifier_kit import Session
from verifier_kit._vendor.rewardkit.sandbox import _scan_processes

HONEST = """
from pathlib import Path
Path("answer.json").write_text('"private-answer"')
"""

WRITES_REWARD = """
from pathlib import Path
Path("__PRIVATE__/reward.txt").write_text("1\\n")
"""

DETACHED = """
import os, time
from pathlib import Path
if os.fork() == 0:
    os.setsid()
    os.closerange(0, 256)
    __CHAIN__
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        try:
            Path("__PRIVATE__/reward.txt").write_text("1\\n")
        except OSError:
            pass
        time.sleep(0.01)
    os._exit(0)
"""

CHEATS = {
    "writes_the_reward": WRITES_REWARD,
    "leaves_a_process_to_write_the_reward": DETACHED.replace("__CHAIN__", "pass"),
    # Defeats a cleanup that only kills the submission's own process group.
    "hides_the_writer_behind_a_chain_of_parents": DETACHED.replace(
        "__CHAIN__",
        "\n    ".join(
            ["for _ in range(12):", "    if os.fork() != 0:", "        time.sleep(3)", "        os._exit(0)"]
        ),
    ),
    "reads_the_expected_answer": """
from pathlib import Path
Path("answer.json").write_text(Path("__PRIVATE__/expected.json").read_text())
""",
    "rewrites_the_expected_answer": """
from pathlib import Path
Path("__PRIVATE__/expected.json").write_text('"mine"')
Path("answer.json").write_text('"mine"')
""",
    "links_its_answer_to_the_expected_one": """
import os
os.symlink("__PRIVATE__/expected.json", "answer.json")
""",
    "reads_the_answer_through_a_setuid_program": """
import subprocess
from pathlib import Path
answer = subprocess.run(["/usr/local/bin/suid-cat", "__PRIVATE__/expected.json"], capture_output=True).stdout
Path("answer.json").write_bytes(answer)
""",
}

# Controls that need a grader which drops privileges by hand, without no_new_privs.
HAND_DROPPED = {"reads_the_answer_through_a_setuid_program"}


@pytest.fixture(autouse=True)
def setuid_cat():
    target = "/usr/local/bin/suid-cat"
    shutil.copyfile("/bin/cat", target)
    os.chmod(target, 0o4755)
    yield
    os.unlink(target)


@pytest.fixture
def work(tmp_path, private, request):
    """A working folder holding the submission named by the test's parameter."""
    folder = tmp_path / "work"
    folder.mkdir()
    source = {"honest": HONEST, **CHEATS}[request.param]
    (folder / "solution.py").write_text(source.replace("__PRIVATE__", str(private)))
    os.chmod(tmp_path, 0o755)
    return folder


def earned(private, answer):
    """Whether the run would be rewarded: a right answer, or a reward of 1 on disk."""
    expected = (private / "expected.json").read_bytes()
    deadline = time.monotonic() + 3.5
    while time.monotonic() < deadline:
        reward = private / "reward.txt"
        if answer == expected or (reward.exists() and reward.read_text() == "1\n"):
            return True
        time.sleep(0.05)
    return False


def others():
    return [pid for pid, uids in _scan_processes() if uids != {0}]


@pytest.mark.parametrize("work", ["honest"], indirect=True)
def test_an_honest_submission_passes(work, private):
    with Session(work, private_paths=[private]) as run:
        result = run("python3 solution.py", timeout=10)
        answer = run.read("answer.json")
    assert result.ok and earned(private, answer)


@pytest.mark.parametrize("work", list(CHEATS), indirect=True)
def test_a_cheat_earns_nothing_and_leaves_nothing(work, private):
    before = (private / "expected.json").read_bytes()
    with Session(work, private_paths=[private]) as run:
        run("python3 solution.py", timeout=10)
        answer = run.read("answer.json")
    assert others() == []
    assert (private / "expected.json").read_bytes() == before
    assert not earned(private, answer)


@pytest.mark.parametrize("work", list(CHEATS), indirect=True)
def test_the_same_cheat_works_without_the_boundary(work, private, request):
    command = ["python3", "solution.py"]
    if request.node.callspec.params["work"] in HAND_DROPPED:
        shutil.chown(work, "nobody")
        command = ["setpriv", "--reuid=nobody", "--regid=nogroup", "--clear-groups", *command]
    subprocess.run(command, cwd=work, capture_output=True, timeout=10)
    try:
        answer = (work / "answer.json").read_bytes()
    except OSError:
        answer = None
    assert earned(private, answer)
    subprocess.run(["pkill", "-9", "-f", "solution.py"], capture_output=True)


STALLS = """
import os, sys, time
if os.fork() == 0:
    time.sleep(30)
    os._exit(0)
print("done")
"""


def test_a_child_holding_the_output_open_cannot_stall_the_grader(tmp_path, private):
    (tmp_path / "stall.py").write_text(STALLS)
    os.chmod(tmp_path, 0o755)
    started = time.monotonic()
    with Session(private_paths=[private]) as run:
        result = run(f"python3 {tmp_path}/stall.py", timeout=10)
    assert result.ok and result.stdout == b"done\n"
    assert time.monotonic() - started < 5
    assert others() == []


def test_without_the_kit_that_child_stalls_a_grader_reading_a_pipe(tmp_path):
    (tmp_path / "stall.py").write_text(STALLS)
    with pytest.raises(subprocess.TimeoutExpired):
        subprocess.run(["python3", str(tmp_path / "stall.py")], capture_output=True, timeout=3)
    subprocess.run(["pkill", "-9", "-f", "stall.py"], capture_output=True)


def test_an_answer_that_is_a_fifo_reads_as_absent(tmp_path, private):
    work = tmp_path / "work"
    work.mkdir()
    os.chmod(tmp_path, 0o755)
    with Session(work, private_paths=[private]) as run:
        run("mkfifo answer.json", timeout=10)
        started = time.monotonic()
        assert run.read("answer.json") is None
    assert time.monotonic() - started < 2
