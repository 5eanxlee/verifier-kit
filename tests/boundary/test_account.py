"""run_as: the grader's own programs as a system account of the image."""

import os
import subprocess
import time

import pytest

from verifier_kit import Fault, run_as


def test_a_command_runs_as_the_account_with_nothing_inherited(settings, private, monkeypatch):
    monkeypatch.setenv("JUDGE_API_KEY", "secret")
    os.chmod(private, 0o755)
    seen = run_as(
        "daemon", f"id -un; env; cat {private}/expected.json", timeout=10, env={"PGDATA": "/data"}, check=False
    )
    lines = seen.text.splitlines()
    assert lines[0] == "daemon" and "PGDATA=/data" in lines and "USER=daemon" in lines
    assert "secret" not in seen.text and "private-answer" not in seen.text and seen.returncode != 0
    assert os.stat(private).st_mode & 0o077 == 0


def test_a_failure_of_the_graders_own_program_is_a_fault(settings):
    with pytest.raises(Fault, match="ended with status 3"):
        run_as("daemon", "echo broken >&2; exit 3", timeout=10)
    assert run_as("daemon", ["sh", "-c", "exit 3"], timeout=10, check=False).returncode == 3
    with pytest.raises(Fault, match="did not finish"):
        run_as("daemon", "sleep 30", timeout=1)
    with pytest.raises(Fault, match="no account"):
        run_as("no-such-account", "true", timeout=10)
    with pytest.raises(Fault, match="other than root"):
        run_as("root", "true", timeout=10)


def test_a_server_left_running_does_not_hold_the_grader(settings):
    began = time.monotonic()
    try:
        started = run_as("daemon", "sleep 60 & echo started", timeout=30)
        assert started.text == "started\n" and time.monotonic() - began < 10
        assert subprocess.run(["pgrep", "-u", "daemon", "sleep"], capture_output=True).stdout.strip()
    finally:
        subprocess.run(["pkill", "-9", "-u", "daemon", "sleep"])
