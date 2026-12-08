"""Tests that need root in a disposable Linux container.

They create users, kill processes by user and change file ownership, so they
are skipped unless VERIFIER_KIT_TEST_CONTAINER=1 says the container may be used up.
Run them with tools/test.sh.
"""

import json
import os
import subprocess
import sys

import pytest

IN_CONTAINER = sys.platform == "linux" and os.geteuid() == 0 and os.environ.get("VERIFIER_KIT_TEST_CONTAINER") == "1"


def pytest_collection_modifyitems(config, items):
    if IN_CONTAINER:
        return
    skip = pytest.mark.skip(reason="needs root in a disposable Linux container (tools/test.sh)")
    for item in items:
        if "boundary" in str(item.fspath):
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def reachable(tmp_path):
    """Let other users pass through pytest's temporary folders, which it creates closed."""
    for folder in (tmp_path, *tmp_path.parents):
        if folder == folder.parent or str(folder) == "/tmp":
            break
        os.chmod(folder, 0o755)


@pytest.fixture
def private(tmp_path):
    """A private folder holding an answer and a reward, as /tests and /logs/verifier do."""
    folder = tmp_path / "private"
    folder.mkdir(mode=0o700)
    (folder / "expected.json").write_text('"private-answer"')
    (folder / "reward.txt").write_text("0\n")
    return folder


@pytest.fixture
def settings(tmp_path, monkeypatch, private):
    """Point the kit at a temporary configuration and verifier folder."""

    def write(**values):
        values.setdefault("private_paths", [str(private)])
        path = tmp_path / "verifier-kit.json"
        path.write_text(json.dumps(values))
        monkeypatch.setenv("VERIFIER_KIT_CONFIG", str(path))
        return path

    monkeypatch.setenv("VERIFIER_KIT_REWARD_DIR", str(tmp_path / "verifier"))
    write()
    return write


@pytest.fixture
def agent():
    """An unprivileged account named agent, as a task's agent image has."""
    if subprocess.run(["id", "agent"], capture_output=True).returncode != 0:
        subprocess.run(["useradd", "--create-home", "--shell", "/bin/sh", "agent"], check=True)
    return "agent"


def sh(script, *, user=None, cwd=None, check=True, env=None, input=None):
    """Run a shell script, optionally as another user, and return the result."""
    command = ["/bin/sh", "-c", script]
    if user:
        command = ["setpriv", f"--reuid={user}", f"--regid={user}", "--init-groups", *command]
    return subprocess.run(command, cwd=cwd, check=check, capture_output=True, env=env, input=input)
