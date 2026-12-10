"""Sessions in namespaces of their own: what two sessions open at once no longer share."""

import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from verifier_kit import Session

pytestmark = pytest.mark.skipif(
    os.environ.get("VERIFIER_KIT_TEST_NAMESPACES") != "1",
    reason="needs a container with SYS_ADMIN, NET_ADMIN and AppArmor off; tools/test.sh runs these in one",
)

LISTEN = (
    "import socket; s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); "
    "s.bind(('127.0.0.1', 5055)); s.listen()\nwhile True:\n    c, _ = s.accept(); c.send(b'reached'); c.close()"
)
CONNECT = "import socket; print(socket.create_connection(('127.0.0.1', 5055), 3).recv(9).decode())"
LEAVE = (
    "echo mark > /tmp/mark && echo mark > /var/tmp/mark && echo mark > /dev/shm/mark"
    " && python3 -c 'import ctypes; ctypes.CDLL(None).shmget(4242, 4096, 0o1666)'"
)
LOOK = (
    "cat /tmp/mark /var/tmp/mark /dev/shm/mark 2>/dev/null;"
    " python3 -c 'import ctypes; print(ctypes.CDLL(None).shmget(4242, 4096, 0o666) >= 0)'"
)


def overlap(private):
    """What a second session finds of a first one while both are open: its marks, its server, its command line."""
    with Session(private_paths=[private]) as first, Session(private_paths=[private]) as second:
        assert first.run(LEAVE, timeout=30).ok
        with first.service(["python3", "-c", LISTEN]) as server:
            time.sleep(0.5)
            found = second.run(LOOK, timeout=30).stdout
            reached = second.run(["python3", "-c", CONNECT], timeout=10).stdout
            named = second.run(["cat", f"/proc/{server.pid}/cmdline"], timeout=10).ok
            # The first session's own view is whole in either case.
            assert first.run(LOOK, timeout=30).stdout == b"mark\nmark\nmark\nTrue\n"
            assert first.run(["python3", "-c", CONNECT], timeout=10).stdout == b"reached\n"
    return found, reached, named


def test_two_sessions_open_at_once_share_nothing(settings, private):
    settings(isolation="namespaces")
    assert overlap(private) == (b"False\n", b"", False)
    assert not any(os.path.lexists(f"{folder}/mark") for folder in ("/tmp", "/var/tmp", "/dev/shm"))


def test_without_namespaces_those_sessions_share_all_of_it(settings, private):
    settings()
    assert overlap(private) == (b"mark\nmark\nmark\nTrue\n", b"reached\n", True)


def test_a_session_sees_its_tree_and_what_the_grader_shares_and_nothing_else_under_tmp(settings, private):
    settings(isolation="namespaces")
    tree, shared = Path(tempfile.mkdtemp(dir="/tmp")), Path(tempfile.mkdtemp(dir="/var/tmp"))
    try:
        for folder in (tree, shared):
            os.chmod(folder, 0o755)
        (tree / "hello.txt").write_text("hello\n")
        (shared / "given.txt").write_text("given\n")
        Path("/tmp/roots-own.txt").write_text("not for the session\n")
        with Session(tree, private_paths=[private], share=[shared]) as run:
            os.chown(shared, run.uid, run.uid)
            seen = run(
                f"cat hello.txt {shared}/given.txt && echo made > made.txt && echo out > {shared}/out.txt", timeout=10
            )
            assert seen.ok and seen.stdout == b"hello\ngiven\n", seen.stderr
            assert run("cat /tmp/roots-own.txt", timeout=10).failed
            # Its own /tmp holds the tree, which lies there, and nothing else.
            assert run("ls /tmp", timeout=10).stdout.split() == [tree.name.encode()]
            # What the session wrote into the shared folder is the grader's to read before the session closes.
            assert (shared / "out.txt").read_text() == "out\n"
        assert (tree / "made.txt").read_text() == "made\n"
    finally:
        shutil.rmtree(tree, ignore_errors=True)
        shutil.rmtree(shared, ignore_errors=True)
        os.unlink("/tmp/roots-own.txt")


def test_inside_its_namespaces_a_command_is_the_sessions_user_and_nothing_more(settings, private):
    settings(isolation="namespaces")
    with Session(private_paths=[private]) as run:
        who = run(
            "id -u; id -G; grep -E 'CapEff|NoNewPrivs' /proc/self/status; pwd; ls /run/verifier-kit >/dev/null && echo listed",
            timeout=10,
        )
        uid = str(run.uid).encode()
        assert who.stdout.split() == [
            uid,
            uid,
            b"CapEff:",
            b"0000000000000000",
            b"NoNewPrivs:",
            b"1",
            str(run.home).encode(),
            b"listed",
        ]
        assert run(["python3", "-c", "import os; os.setuid(0)"], timeout=10).failed
        assert run(f"cat {private}/secret 2>&1; unshare --ipc true 2>&1", timeout=10).failed


def test_closing_ends_the_namespaces_and_leaves_the_containers_view_as_it_was(settings, private):
    settings(isolation="namespaces")
    before = Path("/proc/self/mountinfo").read_text()
    with Session(private_paths=[private]) as run:
        assert run("echo mark > /tmp/mark && sleep 300 &", timeout=10).ok
        holder, entries, base = run._space.process, run._space.entries, run.home.parent
        assert Path("/proc/self/mountinfo").read_text() == before and not os.path.exists("/tmp/mark")
    assert holder.poll() is not None and not base.exists()
    for entry in entries:
        with pytest.raises(OSError):
            os.fstat(entry)
    assert Path("/proc/self/mountinfo").read_text() == before


def test_a_session_on_the_shared_network_is_reached_by_the_grader(settings, private):
    settings(isolation="namespaces")
    reach = lambda: subprocess.run(["python3", "-c", CONNECT], capture_output=True).stdout  # noqa: E731
    with Session(private_paths=[private]) as run, run.service(["python3", "-c", LISTEN]):
        time.sleep(0.5)
        assert reach() == b""
    with Session(private_paths=[private], network="shared") as run, run.service(["python3", "-c", LISTEN]):
        time.sleep(0.5)
        assert reach() == b"reached\n"
        assert run("echo mark > /tmp/mark", timeout=10).ok and not os.path.exists("/tmp/mark")


def test_in_namespaces_commands_start_stop_and_are_measured_as_elsewhere(settings, private):
    settings(isolation="namespaces")
    with Session(private_paths=[private]) as run:
        piped = run("cat", stdin=b"through\n", timeout=20, pipes=True)
        small = run(["true"], timeout=20)
        cut = run("sleep 30", timeout=0.001)
        with run.service("sleep 30") as brief:
            pass
    assert piped.stdout == b"through\n" and 0 < small.max_rss_bytes < 32 * 2**20
    assert cut.timed_out and brief.stop().returncode == -9
