"""Session: commands behind the boundary, limits, cleanup and measurement."""

import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

from verifier_kit import BoundaryError, Limits, Session, Worker, leftovers, measure, outcome, selfcheck
from verifier_kit._vendor.rewardkit.sandbox import _live_processes
from verifier_kit.session import DeadlineReached


@pytest.fixture
def tree(tmp_path):
    folder = tmp_path / "tree"
    folder.mkdir()
    (folder / "hello.txt").write_text("hello\n")
    os.chmod(tmp_path, 0o755)
    return folder


def test_commands_share_the_folder_and_one_user(tree, private):
    with Session(tree, private_paths=[private]) as run:
        first = run("id -u; cat hello.txt; echo made > made.txt", timeout=10)
        second = run(["cat", "made.txt"], timeout=10)
        assert first.ok and second.stdout == b"made\n"
        assert first.stdout.split()[0] == str(run.uid).encode() and run.uid >= 10_000
        assert run.read("made.txt") == b"made\n"


def test_nothing_is_inherited_from_the_grader(tree, private, monkeypatch):
    monkeypatch.setenv("GRADER_SECRET", "s3cret")
    with Session(tree, private_paths=[private], env={"TASK": "one"}) as run:
        seen = run("env", timeout=10, env={"CALL": "two"}).text
    assert "GRADER_SECRET" not in seen and "TASK=one" in seen and "CALL=two" in seen


def test_private_paths_are_closed(tree, private):
    with Session(tree, private_paths=[private]) as run:
        result = run(f"cat {private}/expected.json; echo x > {private}/reward.txt; ls {private}", timeout=10)
    assert result.stdout == b"" and result.stderr.count(b"Permission denied") == 3
    assert (private / "reward.txt").read_text() == "0\n"


def test_a_timeout_stops_the_command_and_everything_it_started(tree, private):
    with Session(tree, private_paths=[private]) as run:
        started = time.monotonic()
        result = run("(setsid sleep 300 &); sleep 300", timeout=1)
        assert result.timed_out and result.failed and time.monotonic() - started < 6
        assert _live_processes(run.uid) == []


def test_processes_are_gone_after_every_command(tree, private):
    with Session(tree, private_paths=[private]) as run:
        assert run("(setsid sh -c 'sleep 300' &); echo started", timeout=10).ok
        assert _live_processes(run.uid) == []


def test_the_process_limit_holds_and_cleanup_still_works(tree, private):
    bomb = "import os, time\nwhile True:\n    try:\n        if os.fork() == 0:\n            time.sleep(60)\n    except OSError:\n        time.sleep(0.05)\n"
    (tree / "bomb.py").write_text(bomb)
    with Session(tree, private_paths=[private], limits=Limits(processes=64)) as run:
        result = run("python3 bomb.py", timeout=3)
        assert result.timed_out
        assert _live_processes(run.uid) == []
        assert run("echo still usable", timeout=10).stdout == b"still usable\n"


def test_commands_start_with_the_signals_a_shell_would_give_them(tree, private):
    """A pipeline's writer dies quietly of SIGPIPE, and a write past the file limit kills with SIGXFSZ."""
    with Session(tree, private_paths=[private], limits=Limits(file_bytes=4096)) as run:
        ignored = run("grep SigIgn /proc/self/status", timeout=10).stdout.split()[1]
        assert int(ignored, 16) == 0
        piped = run("yes | head -c 4; echo", timeout=10)
        assert piped.stdout == b"y\ny\n\n" and piped.stderr == b""
        over = run("exec head -c 8192 /dev/zero > big", timeout=10)
        assert over.returncode == -signal.SIGXFSZ


def test_a_command_can_reopen_its_standard_streams_by_path(tree, private):
    with Session(tree, private_paths=[private]) as run:
        done = run("cat /dev/stdin > /dev/stdout; echo err > /dev/stderr", stdin=b"in\n", timeout=10)
        assert (done.stdout, done.stderr) == (b"in\n", b"err\n")
        with run.service("echo ready > /dev/stderr; cat < /dev/stdin > /dev/stdout", pipe=True) as service:
            service.send(b"ping\n")
            assert service.readline(timeout=10) == b"ping"


def test_a_command_gets_the_locale_it_was_given(tree, private):
    """Python sets a locale variable for itself under a C locale; it must not reach the command."""
    with Session(tree, private_paths=[private]) as run:
        assert b"LC_CTYPE" not in run("env", env={"LANG": "C"}, timeout=10).stdout
        assert b"LC_CTYPE=C\n" in run("env", env={"LANG": "C", "LC_CTYPE": "C"}, timeout=10).stdout
    assert b"LC_CTYPE" not in Worker(private_paths=(private,), env={"LANG": "C"}).run("env", timeout_sec=10).stdout


def test_the_file_size_limit_holds(tree, private):
    with Session(tree, private_paths=[private], limits=Limits(file_bytes=1_000_000)) as run:
        result = run("head -c 5000000 /dev/zero > big.bin", timeout=20)
    assert result.failed and (tree / "big.bin").stat().st_size <= 1_000_000


def test_output_over_the_cap_is_cut_and_marked(tree, private):
    with Session(tree, private_paths=[private], limits=Limits(output_bytes=1000)) as run:
        result = run("head -c 5000 /dev/zero", timeout=10)
    assert result.truncated and result.failed and len(result.stdout) == 1000


def test_output_can_go_to_a_file_of_the_graders(tree, private, tmp_path):
    target = tmp_path / "out.log"
    with Session(tree, private_paths=[private]) as run:
        result = run("echo to-file", timeout=10, stdout=target)
    assert result.stdout == b"" and target.read_text() == "to-file\n" and target.stat().st_uid == 0


def test_a_tree_owned_by_root_cannot_be_changed(tree, private):
    with Session(tree, owner="root", private_paths=[private]) as run:
        result = run(
            "echo x > new.txt; echo y > hello.txt; cat hello.txt; echo z > $HOME/ok && cat $HOME/ok", timeout=10
        )
    assert result.stdout == b"hello\nz\n" and not (tree / "new.txt").exists()


def test_a_tree_owned_by_root_becomes_readable(tree, private):
    (tree / "closed").mkdir(mode=0o700)
    (tree / "closed" / "data.txt").write_text("data\n")
    os.chmod(tree / "closed" / "data.txt", 0o600)
    with Session(tree, owner="root", private_paths=[private]) as run:
        assert run("cat closed/data.txt", timeout=10).stdout == b"data\n"
    assert os.stat(tree / "closed" / "data.txt").st_mode & 0o777 == 0o644


def test_a_large_input_can_come_from_a_file(tree, private, tmp_path):
    source = tmp_path / "input.bin"
    source.write_bytes(b"x" * 3_000_000)
    with Session(tree, private_paths=[private]) as run:
        assert run("wc -c", timeout=10, stdin=source).stdout.split()[0] == b"3000000"


def test_a_missing_program_reports_like_a_shell(tree, private):
    with Session(tree, private_paths=[private]) as run:
        assert run(["no-such-program"], timeout=10).returncode == 127
        assert run("no-such-program", timeout=10).returncode == 127


def test_time_and_memory_are_measured_from_outside(tree, private):
    (tree / "work.py").write_text(
        "x = bytearray(60_000_000)\nfor i in range(0, len(x), 4096):\n    x[i] = 1\nsum(range(3_000_000))\n"
    )
    with Session(tree, private_paths=[private]) as run:
        result = run("python3 work.py", timeout=60)
        quick = measure.sample(run, "true", timeout=10, repeat=3)
    assert result.ok and result.max_rss_bytes > 50_000_000
    assert 0 < result.cpu_seconds <= result.wall_seconds + 0.5
    assert quick.ok and len(quick.results) == 3 and quick.wall < result.wall_seconds


def test_a_command_cut_by_the_deadline_ends_as_the_submissions_failure(tree, private, monkeypatch):
    monkeypatch.setattr(outcome._run, "deadline_at", time.monotonic() + outcome._MARGIN + 1)
    with Session(tree, private_paths=[private]) as run:
        with pytest.raises(DeadlineReached):
            run("sleep 30", timeout=20)
        assert _live_processes(run.uid) == []
    monkeypatch.setattr(outcome._run, "deadline_at", None)


def test_closing_twice_is_harmless_and_frees_the_user(tree, private):
    session = Session(tree, private_paths=[private])
    with session as run:
        run("true", timeout=10)
        folder = session._call_dir
    session.close()
    assert not folder.exists()
    with pytest.raises(RuntimeError):
        session.run("true", timeout=10)


def test_the_self_check_passes_here_and_reports(private):
    facts = selfcheck.run([private])
    assert facts["NoNewPrivs:"] == "1" and facts["uid"] != "0"


def test_the_self_check_fails_when_a_private_path_is_open(tmp_path, monkeypatch):
    from verifier_kit._vendor.rewardkit import sandbox

    open_folder = tmp_path / "open"
    open_folder.mkdir()
    os.chmod(tmp_path, 0o755)
    # A boundary that fails to close the folder, as a broken image might.
    monkeypatch.setattr(sandbox, "_secure_directory", lambda path, mode: (os.chmod(path, 0o777), 0)[1])
    with pytest.raises(BoundaryError):
        selfcheck.run([open_folder])


def test_the_worker_runs_one_command_on_copied_files(tmp_path, private):
    script = tmp_path / "double.py"
    script.write_text("import sys\nprint(int(sys.stdin.read()) * 2)\n")
    result = Worker(private_paths=(private,)).run("python3 double.py", files=[script], stdin=b"21")
    assert (result.returncode, result.stdout) == (0, b"42\n")


def test_the_worker_keeps_the_tasks_private_paths_and_limits(tmp_path, settings):
    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "expected.txt").write_text("hidden\n")
    os.chmod(extra, 0o755)
    settings(private_paths=[str(tmp_path / "private"), str(extra)])
    peek = Worker().run(f"cat {extra}/expected.txt", timeout_sec=10)
    assert peek.returncode != 0 and b"hidden" not in peek.stdout
    seen = Worker(limits=Limits(processes=50, file_bytes=4096)).run(
        "grep -E 'Max (processes|file size)' /proc/self/limits; grep SigIgn /proc/self/status; yes | head -c 2",
        timeout_sec=10,
    )
    file_size, processes, ignored = seen.stdout.splitlines()[:3]
    assert file_size.split()[3] == b"4096" and processes.split()[2] == b"50"
    assert int(ignored.split()[1], 16) == 0 and seen.stderr == ""


def test_a_tree_nested_too_deep_is_the_submissions_failure(tree, private):
    from verifier_kit import Fail

    with Session(tree, private_paths=[private]) as run:
        assert run("mkdir -p " + "/".join(["d"] * 1100) + " && mkdir -p $HOME/" + "/".join(["h"] * 1100), timeout=60).ok
    with pytest.raises(Fail, match="nested more than"):
        Session(tree, owner="root", private_paths=[private]).__enter__()
    subprocess.run(["rm", "-rf", str(tree / "d")], check=True)


def test_a_limit_above_the_containers_own_is_the_graders_mistake(tree, private):
    import resource

    from verifier_kit import Fault

    ceiling = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    if ceiling == resource.RLIM_INFINITY:
        pytest.skip("this container has no ceiling on open files")
    with pytest.raises(Fault, match="above the container"):
        Session(tree, private_paths=[private], limits=Limits(open_files=ceiling + 1)).__enter__()


def test_no_time_left_before_a_command_is_the_deadline(tree, private, monkeypatch):
    monkeypatch.setattr(outcome, "remaining", lambda: 0.0)
    with Session(tree, private_paths=[private]) as run:
        with pytest.raises(DeadlineReached):
            run("true", timeout=5)


def test_a_session_can_list_every_folder_above_its_home_and_change_none(tree, private):
    """A program may read each folder of its own path, and the path to the home must always lead to the home."""
    with Session(tree, private_paths=[private]) as run:
        home = run.home
        assert run(["ls", *map(str, home.parents)], timeout=10).ok
        assert run(f"mv {home} {home}.moved || rmdir {home.parent} || touch {home.parent}/planted", timeout=10).failed
        assert (
            run("echo kept > ~/note && cat $TMPDIR/note && pwd", timeout=10, cwd=home).stdout
            == f"kept\n{home}\n".encode()
        )
        assert os.stat(home).st_uid == run.uid and os.stat(home.parent).st_uid == 0
    assert not home.parent.exists()


def test_the_environment_is_the_same_size_in_every_session(private):
    """A program's stack begins after its environment, so a size that varied with the user would move what a
    program measures about itself, such as a count of instructions, between two sessions."""
    sizes, widths, homes = set(), set(), set()
    for opened in range(60):
        with Session(private_paths=[private]) as run:
            sizes.add(run("wc -c < /proc/self/environ", timeout=10).stdout)
            widths.add(len(str(run.uid)))
            homes.add(len(str(run.home)))
            assert run.home.parent.name == f"{run.uid:010d}"
        if opened >= 5 and len(widths) > 1:
            break
    assert len(widths) > 1, "every user number drawn had the same number of digits"
    assert len(sizes) == 1 and len(homes) == 1


def test_peak_memory_is_counted_from_a_small_helper_and_not_from_the_grader(tree, private):
    ballast = bytearray(150 * 2**20)
    for at in range(0, len(ballast), 4096):
        ballast[at] = 1
    with Session(tree, private_paths=[private]) as run:
        small = run(["true"], timeout=10)
        napping = run.service("sleep 30")
        napping.start()
        time.sleep(0.5)
        stopped = napping.stop()
    assert len(ballast) and 0 < small.max_rss_bytes < 32 * 2**20
    assert 0 < stopped.max_rss_bytes < 32 * 2**20


def test_a_command_cut_before_it_has_begun_is_stopped_and_not_a_fault(tree, private, monkeypatch):
    with Session(tree, private_paths=[private]) as run:
        for _ in range(5):
            cut = run("sleep 30", timeout=0.001)
            assert cut.timed_out and cut.returncode == -signal.SIGKILL
        assert _live_processes(run.uid) == []
        assert run("cat hello.txt", timeout=10).stdout == b"hello\n"
        monkeypatch.setattr(outcome, "remaining", lambda: 0.001)
        with pytest.raises(DeadlineReached):
            run("sleep 30", timeout=20)


def test_a_boundary_that_is_not_established_is_still_a_fault(tree, private):
    with Session(tree, private_paths=[private]) as run:
        os.chmod(private, 0o755)
        with pytest.raises(BoundaryError, match="(?s)establish its protections.*can access private path"):
            run("true", timeout=10)
        os.chmod(private, 0o700)
        with pytest.raises(BoundaryError, match="could not start its launcher"):
            run("true", timeout=10, env={"BAD": "nul\0byte"})
        assert run("true", timeout=10).ok


def test_a_working_directory_is_entered_as_the_user_and_never_as_root(tree, private):
    inner = private / "data"
    inner.mkdir(mode=0o755)
    (inner / "expected.json").write_text("private-answer")
    with Session(tree, private_paths=[private]) as run:
        assert run(f"mkdir real && ln -s {inner} linked && echo here > real/here.txt", timeout=10).ok
        entered = run("cat here.txt", timeout=10, cwd=tree / "real")
        linked = run("cat expected.json", timeout=10, cwd=tree / "linked")
        direct = run("cat expected.json", timeout=10, cwd=inner)
        missing = run("true", timeout=10, cwd=tree / "missing")
    assert entered.stdout == b"here\n"
    for refused in (linked, direct, missing):
        assert refused.returncode == 126 and refused.stdout == b"" and b"verify: cannot enter" in refused.stderr


def test_a_python_without_pidfd_open_runs_sessions(tree, private, monkeypatch):
    monkeypatch.delattr(os, "pidfd_open", raising=False)
    with Session(tree, private_paths=[private]) as run:
        assert run("cat hello.txt", timeout=10).stdout == b"hello\n"
        began = time.monotonic()
        assert run("sleep 30", timeout=0.5).timed_out and time.monotonic() - began < 5
        with run.service("sleep 30") as napping:
            assert napping.alive()


STREAMS = (
    "import os, stat, sys\n"
    "seen = ['pipe' if stat.S_ISFIFO(os.fstat(fd).st_mode) else 'file' for fd in (0, 1, 2)]\n"
    "os.write(1, b'first\\n')\n"
    "for attempt in (lambda: os.lseek(0, 0, 0), lambda: os.ftruncate(1, 0), lambda: os.lseek(1, 0, 0)):\n"
    "    try:\n"
    "        attempt()\n"
    "        seen.append('moved')\n"
    "    except OSError:\n"
    "        seen.append('refused')\n"
    "os.write(1, (' '.join(seen) + ' ' + sys.stdin.read()).encode())\n"
)


def test_with_pipes_a_command_cannot_rewind_its_input_or_take_back_its_output(tree, private):
    (tree / "streams.py").write_text(STREAMS)
    with Session(tree, private_paths=[private]) as run:
        piped = run(["python3", "streams.py"], stdin=b"input\n", timeout=20, pipes=True)
        filed = run(["python3", "streams.py"], stdin=b"input\n", timeout=20)
    assert piped.stdout == b"first\npipe pipe pipe refused refused refused input\n"
    assert filed.stdout == b"file file file moved moved moved input\n"


def test_with_pipes_output_is_captured_under_a_file_limit_of_zero(tree, private):
    with Session(tree, private_paths=[private], limits=Limits(file_bytes=0)) as run:
        piped = run("echo out; echo err >&2", timeout=20, pipes=True)
        written = run("echo x > made.txt", timeout=20, pipes=True)
        filed = run("echo out", timeout=20)
    assert piped.ok and (piped.stdout, piped.stderr) == (b"out\n", b"err\n")
    assert written.returncode == -signal.SIGXFSZ and (tree / "made.txt").read_bytes() == b""
    assert filed.returncode == -signal.SIGXFSZ and filed.stdout == b""


def test_with_pipes_large_streams_pass_whole_and_the_cap_still_cuts(tree, private, tmp_path):
    data = os.urandom(3 * 2**20)
    (tmp_path / "input.bin").write_bytes(data)
    with Session(tree, private_paths=[private], limits=Limits(output_bytes=4 * 2**20, file_bytes=5 * 2**20)) as run:
        echoed = run("cat", stdin=data, timeout=30, pipes=True)
        kept = run(
            "cat; echo done >&2", stdin=tmp_path / "input.bin", stdout=tmp_path / "out.bin", timeout=30, pipes=True
        )
        cut = run("head -c 6000000 /dev/zero; echo end >&2", timeout=30, pipes=True)
        over = run("head -c 6000000 /dev/zero", stdout=tmp_path / "over.bin", timeout=30, pipes=True)
        unread = run("true", stdin=data, timeout=30, pipes=True)
    assert echoed.ok and echoed.stdout == data
    assert kept.ok and (kept.stdout, kept.stderr) == (b"", b"done\n") and (tmp_path / "out.bin").read_bytes() == data
    assert cut.truncated and not cut.ok and cut.stdout == bytes(4 * 2**20) and cut.stderr == b"end\n"
    assert over.truncated and (tmp_path / "over.bin").stat().st_size == 5 * 2**20
    assert unread.ok


def test_with_pipes_a_timeout_keeps_what_was_written_and_leaves_nothing_running(tree, private):
    with Session(tree, private_paths=[private]) as run:
        began = time.monotonic()
        late = run("echo early; (sleep 60 &); sleep 60", timeout=1, pipes=True)
        assert late.timed_out and late.stdout == b"early\n" and time.monotonic() - began < 10
        assert _live_processes(run.uid) == []
        flood = run("yes", timeout=1, pipes=True)
        assert flood.timed_out and flood.truncated and time.monotonic() - began < 20


def test_with_pipes_a_command_can_still_reopen_its_streams_by_path(tree, private):
    with Session(tree, private_paths=[private]) as run:
        done = run(
            "cat /dev/stdin; echo out > /dev/stdout; echo err > /dev/stderr", stdin=b"in\n", timeout=10, pipes=True
        )
    assert done.ok and (done.stdout, done.stderr) == (b"in\nout\n", b"err\n")


def test_namespaces_without_the_privilege_are_a_fault_and_not_a_weaker_boundary(settings, private):
    if os.environ.get("VERIFIER_KIT_TEST_NAMESPACES") == "1":
        pytest.skip("this container has the privilege")
    settings(isolation="namespaces")
    homes = Path("/run/verifier-kit")
    before = sorted(homes.iterdir()) if homes.exists() else []
    with pytest.raises(BoundaryError, match="docker-compose.yaml"):
        Session(private_paths=[private]).__enter__()
    assert sorted(homes.iterdir()) == before
    with pytest.raises(BoundaryError, match="use a Session"):
        Worker(private_paths=(private,)).run("true")
    settings()
    with pytest.raises(BoundaryError, match="isolation"):
        Session(private_paths=[private], network="private").__enter__()


LEAVE = (
    "echo mark > /tmp/mark && echo mark > /dev/shm/mark && echo mark > /tmp/open/mark"
    " && mkdir -p /var/tmp/deep/" + "/".join(["d"] * 1100) + " && echo kept > kept.txt"
    " && python3 -c 'import ctypes; print(ctypes.CDLL(None).shmget(0, 4096, 0o1666))'"
)
MARKS = ("/tmp/mark", "/dev/shm/mark", "/tmp/open/mark", "/var/tmp/deep")


@pytest.fixture
def shared(private):
    """A tree directly in a shared folder, and a folder of root's there that every user may write to."""
    import shutil
    import tempfile

    tree = tempfile.mkdtemp(dir="/tmp")
    os.chmod(tree, 0o755)
    os.makedirs("/tmp/open", exist_ok=True)
    os.chmod("/tmp/open", 0o1777)
    with open("/tmp/open/roots", "w") as own:
        own.write("root's own\n")
    yield tree
    for path in (tree, "/tmp/open", *MARKS):
        shutil.rmtree(path, ignore_errors=True)
        if os.path.lexists(path):
            os.unlink(path)


def test_nothing_a_session_left_in_shared_folders_reaches_the_next(shared, private):
    with Session(shared, private_paths=[private]) as run:
        left = run(LEAVE, timeout=60)
        assert left.ok, left.stderr
        uid, segment = run.uid, int(left.stdout)
        assert ("shm", segment) in leftovers._objects(uid)
    assert [path for path in MARKS if os.path.lexists(path)] == []
    assert leftovers._objects(uid) == []
    # The tree is the session's product, and what root keeps in a shared folder is root's.
    assert open(os.path.join(shared, "kept.txt")).read() == "kept\n" and os.path.exists("/tmp/open/roots")
    with Session(shared, private_paths=[private]) as run:
        assert run("cat /tmp/mark /dev/shm/mark /tmp/open/mark", timeout=10).stdout == b""


def test_without_the_cleanup_those_marks_reach_the_next_session(shared, private, monkeypatch):
    removed = leftovers.remove
    monkeypatch.setattr(leftovers, "remove", lambda uid, keep=(): None)
    with Session(shared, private_paths=[private]) as run:
        assert run(LEAVE, timeout=60).ok
        uid = run.uid
    with Session(shared, private_paths=[private]) as run:
        assert run("cat /tmp/mark /dev/shm/mark /tmp/open/mark", timeout=10).stdout == b"mark\n" * 3
    assert leftovers._objects(uid) != []
    monkeypatch.setattr(leftovers, "remove", removed)
    removed(uid)
    assert leftovers._objects(uid) == [] and [path for path in MARKS if os.path.lexists(path)] == []


def test_a_segment_another_process_still_holds_does_not_stop_the_close(shared, private):
    import ctypes

    libc = ctypes.CDLL(None)
    libc.shmat.restype = ctypes.c_void_p
    libc.shmat.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    libc.shmdt.argtypes = [ctypes.c_void_p]

    def listed(segment):
        rows = open("/proc/sysvipc/shm").read().splitlines()[1:]
        return any(row.split()[1] == str(segment) for row in rows)

    with Session(shared, private_paths=[private]) as run:
        uid, segment = run.uid, int(run(LEAVE, timeout=60).stdout)
        address = libc.shmat(segment, None, 0)
        assert address not in (None, ctypes.c_void_p(-1).value)
    try:
        # The kernel lists a removed segment until the last process attached to it lets go.
        assert listed(segment) and leftovers._objects(uid) == []
    finally:
        libc.shmdt(address)
    assert not listed(segment)


def test_a_worker_leaves_nothing_in_shared_folders_either(private):
    Worker(private_paths=(private,)).run("echo mark > /tmp/worker-mark; echo mark > /dev/shm/worker-mark")
    assert not os.path.lexists("/tmp/worker-mark") and not os.path.lexists("/dev/shm/worker-mark")
