"""Service: long-running programs, readiness, bounded requests and a guaranteed stop."""

import os
import time

import pytest

from verifier_kit import Session, ready
from verifier_kit._vendor.rewardkit.sandbox import _live_processes
from verifier_kit.service import NotReady, ServiceError, ServiceTimeout, http

ECHO = "import sys\nfor line in sys.stdin:\n    print(line.strip().upper(), flush=True)\n"


@pytest.fixture
def tree(tmp_path):
    folder = tmp_path / "tree"
    folder.mkdir()
    (folder / "page.txt").write_text("page\n")
    (folder / "echo.py").write_text(ECHO)
    os.chmod(tmp_path, 0o755)
    return folder


def test_an_http_service_is_waited_for_asked_and_stopped(tree, private):
    with Session(tree, private_paths=[private]) as session:
        with session.service("python3 -m http.server 8731 --bind 127.0.0.1", ready=ready.port(8731)) as server:
            assert server.alive()
            reply = http("GET", "http://127.0.0.1:8731/page.txt", timeout=5)
            assert (reply.status, reply.body) == (200, b"page\n")
        assert _live_processes(session.uid) == []
        with pytest.raises(ServiceError):
            http("GET", "http://127.0.0.1:8731/page.txt", timeout=2)


def test_readiness_by_url_and_by_output(tree, private):
    with Session(tree, private_paths=[private]) as session:
        with session.service(
            "python3 -m http.server 8732 --bind 127.0.0.1", ready=ready.url("http://127.0.0.1:8732/page.txt")
        ):
            pass
        with session.service("echo listening; sleep 30", ready=ready.output("listening")) as quiet:
            assert quiet.output() == b"listening\n"


def test_a_line_protocol_over_standard_streams(tree, private):
    with Session(tree, private_paths=[private]) as session:
        with session.service(["python3", "-u", "echo.py"], pipe=True) as echo:
            assert echo.request(b"one") == b"ONE"
            assert echo.request(b"two\n") == b"TWO"
            result = echo.stop()
        assert result.returncode != 0 or result.stdout == b""


def test_a_length_framed_reply_is_read_exactly(tree, private):
    with Session(tree, private_paths=[private]) as session:
        with session.service("printf 'Content-Length: 5\\r\\n\\r\\nhelloREST'; sleep 30", pipe=True) as framed:
            assert framed.readline(timeout=5) == b"Content-Length: 5\r"
            assert framed.readline(timeout=5) == b"\r"
            assert framed.read(5, timeout=5) == b"hello"
            with pytest.raises(ServiceError):
                framed.read(100, timeout=1)


def test_a_silent_service_fails_the_request_not_the_grader(tree, private):
    with Session(tree, private_paths=[private]) as session:
        with session.service("sleep 30", pipe=True) as mute:
            started = time.monotonic()
            with pytest.raises(ServiceTimeout, match="did not answer"):
                mute.readline(timeout=1)
            with pytest.raises(ServiceTimeout):
                mute.request(b"anyone?", timeout=1)
            assert time.monotonic() - started < 4


def test_a_service_that_exits_or_never_listens_is_not_ready(tree, private):
    with Session(tree, private_paths=[private]) as session:
        with pytest.raises(NotReady, match="exited"):
            session.service("echo bye >&2; exit 3", ready=ready.port(8733)).start()
        with pytest.raises(NotReady, match="not ready within"):
            session.service("sleep 30", ready=ready.port(8733), ready_timeout=1).start()
        assert _live_processes(session.uid) == []


def test_stopping_kills_what_the_service_started(tree, private):
    with Session(tree, private_paths=[private]) as session:
        with session.service("(setsid sleep 300 &); sleep 300", ready=None):
            time.sleep(0.3)
            assert len(_live_processes(session.uid)) >= 2
        assert _live_processes(session.uid) == []


def test_commands_can_run_beside_a_service(tree, private):
    with Session(tree, private_paths=[private]) as session:
        with session.service("python3 -m http.server 8734 --bind 127.0.0.1", ready=ready.port(8734)) as server:
            assert session.run("echo beside", timeout=10).stdout == b"beside\n"
            assert server.alive()
            assert http("GET", "http://127.0.0.1:8734/page.txt", timeout=5).status == 200


def test_a_reply_sent_a_byte_at_a_time_runs_out_of_time(tree, private):
    from verifier_kit import ServiceTimeout
    from verifier_kit.service import http

    dribble = (
        "import socket, time\n"
        "server = socket.create_server(('127.0.0.1', 18931))\n"
        "print('listening', flush=True)\n"
        "peer, _ = server.accept()\n"
        "peer.recv(4096)\n"
        "peer.sendall(b'HTTP/1.1 200 OK\\r\\nContent-Length: 600\\r\\n\\r\\n')\n"
        "for _ in range(600):\n"
        "    peer.sendall(b'x')\n"
        "    time.sleep(0.5)\n"
    )
    (tree / "dribble.py").write_text(dribble)
    with Session(tree, private_paths=[private]) as session:
        with session.service(["python3", "-u", "dribble.py"], ready=ready.output("listening"), ready_timeout=20):
            began = time.monotonic()
            with pytest.raises(ServiceTimeout):
                http("GET", "http://127.0.0.1:18931/", timeout=2)
            assert time.monotonic() - began < 6


def test_a_crashed_service_left_to_the_session_is_not_a_fault(tree, private):
    with Session(tree, private_paths=[private]) as session:
        crashed = session.service("exit 3")
        crashed.start()
        deadline = time.monotonic() + 10
        while crashed.alive() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not crashed.alive()
