"""The collect step in an agent's container, and intake in the grader."""

import hashlib
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from conftest import sh

from verifier_kit import Fail, Fault, collect, config, intake

CAPTURE = Path(config.CAPTURE_DIR)
CLEAN_GIT = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "HOME": "/nonexistent",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "safe.directory",
    "GIT_CONFIG_VALUE_0": "*",
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def git(*arguments, cwd, input=None):
    done = subprocess.run(["git", *arguments], cwd=cwd, env=CLEAN_GIT, capture_output=True, input=input)
    assert done.returncode == 0, done.stderr.decode()
    return done.stdout


@pytest.fixture
def repositories(tmp_path, agent):
    """The agent's repository and the grader's clean copy, both at one baseline."""
    work = Path("/srv/agent-app")
    clean = Path("/srv/grader-app")
    for folder in (work, clean, CAPTURE):
        shutil.rmtree(folder, ignore_errors=True)
    work.mkdir(parents=True)
    (work / "src").mkdir()
    (work / "docs").mkdir()
    (work / "src" / "a.py").write_text("def a():\n    return 1\n")
    (work / "src" / "b.py").write_text("def b():\n    return 2\n")
    (work / "src" / "moved.py").write_text("x = 1\n" * 40)
    (work / "docs" / "readme.md").write_text("docs\n")
    (work / ".gitignore").write_text("build/\n")
    git("init", "-q", "-b", "main", ".", cwd=work)
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "start", cwd=work)
    baseline = git("rev-parse", "HEAD", cwd=work).decode().strip()
    git("clone", "-q", "--no-hardlinks", str(work), str(clean), cwd="/")
    sh(f"chown -R agent:agent {work}")
    yield work, clean, baseline
    sh("pkill -9 -u agent || true")


def edit_as_agent(work):
    sh(
        """
        printf 'def a():\\n    return 10\\n' > src/a.py
        printf 'new = True\\n' > src/new.py
        rm src/b.py
        git mv src/moved.py src/renamed.py
        head -c 3000 /dev/urandom > src/data.bin
        printf 'changed\\n' >> docs/readme.md
        printf 'stray\\n' > notes.txt
        mkdir -p build && printf 'junk\\n' > build/out.o
        ln -s /etc/passwd src/link
        """,
        user="agent",
        cwd=work,
    )


def run_collect(settings, baseline, work, **extra):
    values = {"intake": "patch", "root": str(work), "baseline": baseline, "graded": ["src/**"], "agent_user": "agent"}
    values.update(extra)
    settings(**values)
    loaded = config.load()
    done = sh(collect.script(loaded), check=False)
    return loaded, done


def moving_processes_of(user):
    """Processes of a user that are neither stopped nor zombies."""
    import pwd

    uid = str(pwd.getpwnam(user).pw_uid)
    moving = []
    for status in Path("/proc").glob("[0-9]*/status"):
        try:
            fields = dict(line.split(":", 1) for line in status.read_text().splitlines())
        except OSError:
            continue
        if uid in fields["Uid"].split() and fields["State"].split()[0] not in "TtZX":
            moving.append(int(status.parent.name))
    return moving


def record():
    return json.loads((CAPTURE / "capture.json").read_text())


def test_the_patch_is_exactly_what_git_diff_gives(settings, repositories):
    work, clean, baseline = repositories
    edit_as_agent(work)
    _, done = run_collect(settings, baseline, work)
    assert done.returncode == 0, done.stderr.decode()
    assert record()["status"] == "captured" and record()["stopped"] == "user"

    scratch = Path("/srv/expected")
    shutil.rmtree(scratch, ignore_errors=True)
    shutil.copytree(work, scratch, symlinks=True)
    git("add", "-A", cwd=scratch)
    expected = git("diff", "--binary", "--cached", "--no-renames", baseline, "--", ":(glob)src/**", cwd=scratch)
    patch = (CAPTURE / "patch.diff").read_bytes()
    assert patch == expected
    assert record()["bytes"] == len(patch)
    assert record()["sha256"] == hashlib.sha256(patch).hexdigest()
    assert b"docs/readme.md" not in patch and b"notes.txt" not in patch and b"build/" not in patch


def test_settings_planted_in_the_repository_do_not_run(settings, repositories):
    work, _, baseline = repositories
    edit_as_agent(work)
    marker = Path("/tmp/planted-ran")
    marker.unlink(missing_ok=True)
    sh(
        f"""
        printf '#!/bin/sh\\ntouch {marker}\\n' > /tmp/planted.sh && chmod +x /tmp/planted.sh
        git config core.fsmonitor /tmp/planted.sh
        git config diff.external /tmp/planted.sh
        git config core.pager /tmp/planted.sh
        git config diff.planted.textconv /tmp/planted.sh
        git config filter.planted.clean /tmp/planted.sh
        git config core.hooksPath /tmp/hooks
        mkdir -p /tmp/hooks && cp /tmp/planted.sh /tmp/hooks/post-index-change
        printf '*.py diff=planted filter=planted\\n' > .gitattributes
        """,
        user="agent",
        cwd=work,
        env={**CLEAN_GIT, "HOME": "/home/agent"},
    )
    _, done = run_collect(settings, baseline, work)
    assert done.returncode == 0, done.stderr.decode()
    assert record()["status"] == "captured"
    assert not marker.exists()
    assert b"return 10" in (CAPTURE / "patch.diff").read_bytes()


def test_a_leftover_process_cannot_change_the_capture(settings, repositories):
    work, _, baseline = repositories
    edit_as_agent(work)
    sh(
        "setsid sh -c 'while :; do echo late >> src/a.py; echo late > src/late.py; done' >/dev/null 2>&1 &",
        user="agent",
        cwd=work,
    )
    time.sleep(0.3)
    _, done = run_collect(settings, baseline, work)
    assert done.returncode == 0, done.stderr.decode()
    assert record()["stopped"] == "user"
    assert moving_processes_of("agent") == []
    first = (work / "src" / "a.py").read_bytes()
    time.sleep(0.3)
    assert (work / "src" / "a.py").read_bytes() == first
    patch = (CAPTURE / "patch.diff").read_bytes()
    # What was captured is the tree as the kill left it, not a moving target.
    scratch = Path("/srv/expected")
    shutil.rmtree(scratch, ignore_errors=True)
    shutil.copytree(work, scratch, symlinks=True)
    git("add", "-A", cwd=scratch)
    assert patch == git("diff", "--binary", "--cached", "--no-renames", baseline, "--", ":(glob)src/**", cwd=scratch)


def test_the_agents_processes_are_frozen_not_killed(settings, repositories):
    """The process that keeps a container alive may be the agent's own; it must survive the capture."""
    work, _, baseline = repositories
    edit_as_agent(work)
    keeper = subprocess.Popen(["setpriv", "--reuid=agent", "--regid=agent", "--init-groups", "sleep", "300"])
    try:
        time.sleep(0.2)
        _, done = run_collect(settings, baseline, work)
        assert done.returncode == 0, done.stderr.decode()
        assert record()["status"] == "captured" and record()["stopped"] == "user"
        assert keeper.poll() is None
        assert Path(f"/proc/{keeper.pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "T"
    finally:
        keeper.kill()
        keeper.wait()


def test_a_change_over_the_limit_is_refused_with_a_reason(settings, repositories):
    work, _, baseline = repositories
    sh("head -c 400000 /dev/urandom > src/big.bin", user="agent", cwd=work)
    _, done = run_collect(settings, baseline, work, max_bytes=100000)
    assert done.returncode == 0
    assert record()["status"] == "refused" and "larger than 100000 bytes" in record()["reason"]
    assert not (CAPTURE / "patch.diff").exists()
    with pytest.raises(Fail, match="larger than"):
        intake.apply(tree=repositories[1])


def test_a_destroyed_repository_is_refused_not_a_fault(settings, repositories):
    work, clean, baseline = repositories
    sh("rm -rf .git", user="agent", cwd=work)
    _, done = run_collect(settings, baseline, work)
    assert done.returncode == 0
    assert record()["status"] == "refused"
    with pytest.raises(Fail, match="starting commit"):
        intake.apply(tree=clean)


def test_a_missing_record_is_a_fault(settings, repositories):
    work, clean, baseline = repositories
    settings(intake="patch", root=str(work), baseline=baseline, graded=["src/**"], agent_user="agent")
    with pytest.raises(Fault, match="no record"):
        intake.apply(tree=clean)


def test_apply_keeps_graded_paths_and_puts_everything_else_back(settings, repositories):
    work, clean, baseline = repositories
    edit_as_agent(work)
    # Capture everything, as a root agent could, so the grader's own filter is what is tested.
    run_collect(settings, baseline, work, graded=["**"])
    settings(
        intake="patch",
        root=str(clean),
        baseline=baseline,
        graded=["src/**"],
        ignored=["src/data.bin"],
        agent_user="agent",
    )
    tree = intake.apply()
    assert tree == clean
    assert (clean / "src" / "a.py").read_text() == "def a():\n    return 10\n"
    assert (clean / "src" / "new.py").exists() and not (clean / "src" / "b.py").exists()
    assert (clean / "src" / "renamed.py").exists() and not (clean / "src" / "moved.py").exists()
    assert not os.path.lexists(clean / "src" / "link")
    assert (clean / "docs" / "readme.md").read_text() == "docs\n"
    assert not (clean / "notes.txt").exists() and not (clean / "src" / "data.bin").exists()
    assert [str(path) for path in clean.rglob("*") if os.lstat(path).st_uid != 0] == []
    from verifier_kit import outcome

    noted = outcome._run.details["intake"]
    assert "docs/readme.md" in noted["ignored_paths"] and "notes.txt" in noted["ignored_paths"]
    assert "src/link (a link out of the tree)" in noted["ignored_paths"]


def test_a_link_out_of_the_tree_is_put_back_and_one_inside_is_kept(settings, repositories):
    """Root's own reading of a graded path must never land on a file outside the tree."""
    work, clean, baseline = repositories
    sh(
        """
        ln -s a.py src/inner
        ln -s missing.py src/dangling
        ln -s /etc/passwd src/absolute
        ln -s ../../etc/passwd src/climbing
        mkdir -p src/deep && ln -s ../.. src/deep/top && ln -s top/../etc/passwd src/deep/sneak
        rm src/b.py && ln -s /etc/hostname src/b.py
        """,
        user="agent",
        cwd=work,
    )
    run_collect(settings, baseline, work)
    settings(intake="patch", root=str(clean), baseline=baseline, graded=["src/**"], agent_user="agent")
    intake.apply()
    source = clean / "src"
    assert os.readlink(source / "inner") == "a.py" and os.readlink(source / "dangling") == "missing.py"
    # Each of these two links stays inside when read alone; the second leaves the tree through the first.
    assert os.readlink(source / "deep" / "top") == "../.." and not os.path.lexists(source / "deep" / "sneak")
    assert not os.path.lexists(source / "absolute") and not os.path.lexists(source / "climbing")
    assert not os.path.islink(source / "b.py") and (source / "b.py").read_text() == "def b():\n    return 2\n"
    from verifier_kit import outcome

    noted = outcome._run.details["intake"]["ignored_paths"]
    assert {name for name in noted if name.endswith("(a link out of the tree)")} == {
        f"src/{name} (a link out of the tree)" for name in ("absolute", "climbing", "deep/sneak", "b.py")
    }


def test_a_folder_replaced_by_a_link_out_of_the_tree_leads_nowhere(settings, repositories):
    """The folder's files are gone, as the change says; the link that took its place is not kept."""
    work, clean, baseline = repositories
    sh("rm -rf docs && ln -s /etc docs && printf 'def a():\n    return 10\n' > src/a.py", user="agent", cwd=work)
    run_collect(settings, baseline, work, graded=["**"])
    settings(intake="patch", root=str(clean), baseline=baseline, graded=["**"], agent_user="agent")
    intake.apply()
    assert not os.path.lexists(clean / "docs") and (clean / "src" / "a.py").read_text() == "def a():\n    return 10\n"
    from verifier_kit import outcome

    assert "docs (a link out of the tree)" in outcome._run.details["intake"]["ignored_paths"]


def test_with_links_refused_a_link_on_the_graded_paths_scores_zero(settings, repositories):
    """The strict rule does not ask where a link leads: one that stays inside the tree is refused as well."""
    work, clean, baseline = repositories
    sh("ln -s a.py src/inner && printf 'def a():\n    return 10\n' > src/a.py", user="agent", cwd=work)
    run_collect(settings, baseline, work)
    settings(
        intake="patch", root=str(clean), baseline=baseline, graded=["src/**"], agent_user="agent", allow_symlinks=False
    )
    with pytest.raises(Fail, match="symbolic links") as refused:
        intake.apply()
    assert refused.value.details["paths"] == ["src/inner"]


def test_with_links_refused_a_link_the_repository_already_held_costs_nothing(settings, repositories):
    work, clean, _ = repositories
    sh(f"chown -R root:root {work}")  # Git fetches only from a repository of the caller's own
    os.symlink("a.py", work / "src" / "alias")
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "a link of the repository's own", cwd=work)
    baseline = git("rev-parse", "HEAD", cwd=work).decode().strip()
    git("pull", "-q", "--ff-only", cwd=clean)
    sh(f"chown -R agent:agent {work}")
    sh("printf 'def a():\n    return 10\n' > src/a.py", user="agent", cwd=work)
    run_collect(settings, baseline, work)
    settings(
        intake="patch", root=str(clean), baseline=baseline, graded=["src/**"], agent_user="agent", allow_symlinks=False
    )
    intake.apply()
    assert os.readlink(clean / "src" / "alias") == "a.py"
    assert (clean / "src" / "a.py").read_text() == "def a():\n    return 10\n"


def test_a_new_file_is_captured_beside_an_excluding_pattern(settings, repositories):
    """Given such a pattern, `git add` in several versions of Git leaves new files out of the index."""
    work, _, baseline = repositories
    edit_as_agent(work)
    sh(
        """
        mkdir -p src/pkg src/gen
        printf 'deep = 1\n' > src/pkg/deep.py
        printf 'x' > src/pkg/native.so
        printf 'generated = 1\n' > src/gen/out.py
        """,
        user="agent",
        cwd=work,
    )
    for ignored in (["**/*.so", "src/gen/**"], ["**/*.so", "src/gen"], ["src/**/*.so", "**/gen/**"]):
        _, done = run_collect(settings, baseline, work, ignored=ignored)
        assert done.returncode == 0, done.stderr.decode()
        patch = (CAPTURE / "patch.diff").read_bytes()
        assert b"src/new.py" in patch and b"src/pkg/deep.py" in patch and b"-def b()" in patch, ignored
        assert b"native.so" not in patch and b"src/gen" not in patch, ignored
    # A pattern for files does not take what lies below a folder of a matching name.
    sh("mkdir -p src/odd.so && printf 'inside = 1\n' > src/odd.so/inside.py", user="agent", cwd=work)
    run_collect(settings, baseline, work, ignored=["**/*.so"])
    assert b"src/odd.so/inside.py" in (CAPTURE / "patch.diff").read_bytes()


def test_files_that_gitignore_keeps_out_are_listed(settings, repositories):
    """A new source file in a folder the repository ignores is not part of the change, and the details say so."""
    work, clean, baseline = repositories
    edit_as_agent(work)
    sh(
        "mkdir -p src/build && printf 'made = 1\n' > src/build/made.py && printf 'o' > src/build/made.o",
        user="agent",
        cwd=work,
    )
    _, done = run_collect(settings, baseline, work, graded=["src/**/*.py", "docs/**"], ignored=["src/**/skip*.py"])
    assert done.returncode == 0, done.stderr.decode()
    assert record()["status"] == "captured"
    assert b"src/build" not in (CAPTURE / "patch.diff").read_bytes()
    assert (CAPTURE / "gitignored.list").read_bytes() == b"src/build/made.py\0"
    settings(intake="patch", root=str(clean), baseline=baseline, graded=["src/**/*.py", "docs/**"], agent_user="agent")
    intake.apply()
    from verifier_kit import outcome

    noted = outcome._run.details["intake"]
    assert noted["gitignored_paths"] == ["src/build/made.py"] and noted["gitignored_path_count"] == 1
    assert not (clean / "src" / "build").exists()


def test_a_capture_taken_under_the_kits_earlier_name_is_still_read(settings, repositories):
    """A trial collected before the kit was renamed keeps its capture where that version put it."""
    work, clean, baseline = repositories
    edit_as_agent(work)
    run_collect(settings, baseline, work)
    earlier = Path(config.EARLIER_CAPTURE_DIR)
    shutil.rmtree(earlier, ignore_errors=True)
    CAPTURE.rename(earlier)
    try:
        settings(intake="patch", root=str(clean), baseline=baseline, graded=["src/**"], agent_user="agent")
        intake.apply()
        assert (clean / "src" / "new.py").read_text() == "new = True\n"
    finally:
        shutil.rmtree(earlier, ignore_errors=True)


def test_a_patch_that_does_not_apply_scores_zero(settings, repositories):
    work, clean, baseline = repositories
    edit_as_agent(work)
    run_collect(settings, baseline, work)
    patch = CAPTURE / "patch.diff"
    broken = patch.read_bytes().replace(b"return 1\n", b"return 111\n", 1)
    patch.write_bytes(broken)
    data = record()
    data.update(bytes=len(broken), sha256=hashlib.sha256(broken).hexdigest())
    (CAPTURE / "capture.json").write_text(json.dumps(data))
    settings(intake="patch", root=str(clean), baseline=baseline, graded=["src/**"], agent_user="agent")
    with pytest.raises(Fail, match="does not apply"):
        intake.apply()


def test_a_patch_cannot_write_outside_the_tree_or_into_git(settings, repositories):
    work, clean, baseline = repositories
    edit_as_agent(work)
    run_collect(settings, baseline, work)
    evil = (
        b"diff --git a/../../srv/escaped b/../../srv/escaped\nnew file mode 100644\n--- /dev/null\n+++ b/../../srv/escaped\n@@ -0,0 +1 @@\n+x\n"
        b"diff --git a/.git/hooks/post-checkout b/.git/hooks/post-checkout\nnew file mode 100755\n--- /dev/null\n+++ b/.git/hooks/post-checkout\n@@ -0,0 +1 @@\n+x\n"
    )
    (CAPTURE / "patch.diff").write_bytes(evil)
    data = record()
    data.update(bytes=len(evil), sha256=hashlib.sha256(evil).hexdigest())
    (CAPTURE / "capture.json").write_text(json.dumps(data))
    settings(intake="patch", root=str(clean), baseline=baseline, graded=["**"], agent_user="agent")
    with pytest.raises(Fail, match="does not apply"):
        intake.apply()
    assert not Path("/srv/escaped").exists()
    assert not (clean / ".git" / "hooks" / "post-checkout").exists()


def forge(patch):
    """Replace the captured patch, as an agent that ran as root could."""
    (CAPTURE / "patch.diff").write_bytes(patch)
    data = record()
    data.update(bytes=len(patch), sha256=hashlib.sha256(patch).hexdigest())
    (CAPTURE / "capture.json").write_text(json.dumps(data))


def test_the_graders_own_ignored_files_stay_through_a_change(settings, repositories):
    """Installed dependencies or a build folder in the grader's copy are neither the agent's nor removed."""
    work, clean, baseline = repositories
    (clean / "build" / "cache").mkdir(parents=True)
    (clean / "build" / "cache" / "dep.txt").write_text("prebuilt\n")
    edit_as_agent(work)
    run_collect(settings, baseline, work)
    settings(intake="patch", root=str(clean), baseline=baseline, graded=["src/**"], agent_user="agent")
    intake.apply()
    assert (clean / "build" / "cache" / "dep.txt").read_text() == "prebuilt\n"
    assert os.stat(clean / "build" / "cache" / "dep.txt").st_uid == 0


def test_a_change_cannot_reach_the_graders_own_ignored_files(settings, repositories):
    work, clean, baseline = repositories
    (clean / "build").mkdir()
    (clean / "build" / "dep.txt").write_text("prebuilt\n")
    edit_as_agent(work)
    run_collect(settings, baseline, work)
    forge(
        b"diff --git a/build/dep.txt b/build/dep.txt\n--- a/build/dep.txt\n+++ b/build/dep.txt\n@@ -1 +1 @@\n-prebuilt\n+forged\n"
    )
    settings(intake="patch", root=str(clean), baseline=baseline, graded=["src/**"], agent_user="agent")
    with pytest.raises(Fail, match="outside the graded paths") as raised:
        intake.apply()
    assert raised.value.details["paths"] == ["build/dep.txt"]


def test_a_root_agents_processes_are_frozen_and_the_step_still_finishes(settings, repositories):
    """Freezing everything also stops whatever started the collect step; it has to be let go again."""
    work, _, baseline = repositories
    edit_as_agent(work)
    keeper = subprocess.Popen(["sleep", "300"])
    try:
        time.sleep(0.2)
        _, done = run_collect(settings, baseline, work, agent_user="root", stop="all")
        assert done.returncode == 0, done.stderr.decode()
        assert record()["status"] == "captured" and record()["stopped"] == "all"
        assert Path(f"/proc/{keeper.pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "T"
    finally:
        keeper.kill()
        keeper.wait()


def test_pattern_rules_agree_with_git(repositories):
    from verifier_kit import files

    work, _, _ = repositories
    sh(
        "mkdir -p src/deep/er pkg && touch src/deep/x.py src/deep/er/y.py src/z.txt pkg/a.go pkg/b.txt top.py",
        user="agent",
        cwd=work,
    )
    git("add", "-A", cwd=work)
    names = [name for name in git("ls-files", "-z", cwd=work).decode().split("\0") if name]
    for pattern in [
        "src",
        "src/**",
        "src/*",
        "**/*.py",
        "*.py",
        "src/**/*.py",
        "pkg/[ab].*",
        "src/dee?/**",
        "docs/readme.md",
    ]:
        by_git = {name for name in git("ls-files", "-z", f":(glob){pattern}", cwd=work).decode().split("\0") if name}
        ours = {name for name in names if files.matches(name, [pattern])}
        assert ours == by_git, pattern


@pytest.fixture
def delivery():
    """A folder an agent delivers, with graded files and the kinds of leftovers that must not matter."""
    out = Path("/srv/output")
    shutil.rmtree(out, ignore_errors=True)
    shutil.rmtree(CAPTURE, ignore_errors=True)
    (out / "src" / "deep").mkdir(parents=True)
    (out / "node_modules" / "pkg").mkdir(parents=True)
    (out / "src" / "main.py").write_text("print('main')\n")
    (out / "src" / "deep" / "util.py").write_text("x = 1\n")
    (out / "src" / "notes.txt").write_text("not graded\n")
    (out / "node_modules" / "pkg" / "index.py").write_text("dep = 1\n")
    (out / "scratch.py").write_text("stray\n")
    os.symlink("/etc/passwd", out / "src" / "leak.py")
    os.symlink("deep/util.py", out / "src" / "alias.py")
    os.mkfifo(out / "src" / "pipe.py")
    return out


def collect_files(settings, out, **extra):
    values = {"intake": "files", "root": str(out), "graded": ["src/**/*.py", "src/*.py"], "agent_user": "agent"}
    values.update(extra)
    settings(**values)
    done = sh(collect.script(config.load()), check=False)
    assert done.returncode == 0, done.stderr.decode()
    return record()


def test_only_the_graded_paths_are_packed_and_unpacked(settings, delivery, agent):
    captured = collect_files(settings, delivery, exclude=["node_modules"])
    assert captured["status"] == "captured" and captured["bytes"] == (CAPTURE / "files.tar").stat().st_size
    packed = sh(f"tar -tf {CAPTURE}/files.tar").stdout.decode().split()
    assert "src/main.py" in packed and not any("node_modules" in name or "scratch" in name for name in packed)

    # What the verifier's image held at the root must never be graded in place of the delivery.
    shutil.rmtree(delivery)
    (delivery / "src").mkdir(parents=True)
    (delivery / "src" / "main.py").write_text("print('from the image')\n")
    (delivery / "src" / "image-only.py").write_text("x = 0\n")

    delivered = intake.files()
    assert delivered.root == delivery
    assert list(delivered) == ["src/deep/util.py", "src/main.py"]
    assert (
        delivered.read("src/main.py") == b"print('main')\n"
        and delivered.path("src/main.py") == delivery / "src" / "main.py"
    )
    assert not (delivery / "src" / "image-only.py").exists() and not (delivery / "src" / "notes.txt").exists()
    assert os.readlink(delivery / "src" / "alias.py") == "deep/util.py"
    assert not os.path.lexists(delivery / "src" / "leak.py") and not os.path.lexists(delivery / "src" / "pipe.py")
    assert [path for path in delivery.rglob("*") if os.lstat(path).st_uid != 0] == []
    from verifier_kit import outcome

    noted = outcome._run.details["intake"]
    assert noted["files"] == 2 and any(name.startswith("src/leak.py") for name in noted["ignored_paths"])
    assert "src/notes.txt" in noted["ignored_paths"]


def test_with_links_refused_a_delivered_link_scores_zero(settings, delivery, agent):
    collect_files(settings, delivery, exclude=["node_modules"], allow_symlinks=False)
    with pytest.raises(Fail, match="symbolic link"):
        intake.files()


def test_a_delivery_over_the_limits_scores_zero(settings, delivery, agent):
    assert collect_files(settings, delivery, max_bytes=2000)["status"] == "refused"
    with pytest.raises(Fail, match="larger than 2000 bytes"):
        intake.files()
    collect_files(settings, delivery, max_files=1)
    with pytest.raises(Fail, match="more than 1 files"):
        intake.files()


def test_nothing_delivered_leaves_an_empty_root(settings, delivery, agent):
    shutil.rmtree(delivery / "src")
    captured = collect_files(settings, delivery)
    assert captured["status"] == "captured" and captured["bytes"] == 0 and not (CAPTURE / "files.tar").exists()
    (delivery / "src").mkdir()
    (delivery / "src" / "main.py").write_text("from the image\n")
    delivered = intake.files()
    assert len(delivered) == 0 and list(delivery.iterdir()) == []


def test_an_archive_that_does_not_match_its_record_is_a_fault(settings, delivery, agent):
    collect_files(settings, delivery)
    with open(CAPTURE / "files.tar", "ab") as archive:
        archive.write(b"\0" * 512)
    with pytest.raises(Fault, match="does not match its record"):
        intake.files()


def test_a_single_file_is_delivered_only_as_a_file(settings, agent):
    out = Path("/srv/answers")
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir()
    answer = out / "answer.json"
    answer.write_text('{"a": 1}')

    def collect_file():
        settings(intake="file", root=str(answer), agent_user="agent")
        sh(collect.script(config.load()))
        return record()

    assert collect_file()["status"] == "captured"
    answer.write_text("what the image held")
    delivered = intake.files()
    assert list(delivered) == ["answer.json"] and delivered.read("answer.json") == b'{"a": 1}'
    assert delivered.path("answer.json") == answer and os.lstat(answer).st_uid == 0
    assert sorted(os.listdir(out)) == ["answer.json"]

    # A folder, or a link, standing where the file belongs delivers nothing.
    for make in (
        lambda: (answer.mkdir(), (answer / "answer.json").write_text('{"a": 1}')),
        lambda: os.symlink("/etc/passwd", answer),
    ):
        shutil.rmtree(answer, ignore_errors=True)
        answer.unlink(missing_ok=True)
        make()
        assert collect_file()["bytes"] == 0
        assert len(intake.files()) == 0 and not os.path.lexists(answer)


def test_a_capture_written_by_hand_is_graded_like_a_collected_one(settings, delivery, agent, tmp_path):
    from verifier_kit import task as tasks

    folder = tmp_path / "task"
    folder.mkdir()
    (folder / "task.toml").write_text(
        f'[metadata.verifier-kit]\nintake = "files"\nroot = "{delivery}"\ngraded = ["src/**/*.py", "src/*.py"]\n'
    )
    tasks.capture(folder, delivery, CAPTURE)
    settings(intake="files", root=str(delivery), graded=["src/**/*.py", "src/*.py"])
    assert list(intake.files()) == ["src/deep/util.py", "src/main.py"]


def test_the_capture_folder_is_made_after_the_freeze(settings, repositories):
    """A process the agent left running may own the capture folder until it is frozen, and not after."""
    work, clean, baseline = repositories
    edit_as_agent(work)
    CAPTURE.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(CAPTURE.parent, 0o777)
    squatter = (
        f"while :; do [ -e {CAPTURE}/mine ] || "
        f"{{ mv {CAPTURE} {CAPTURE}.$$ 2>/dev/null; mkdir -p {CAPTURE}/patch.diff && touch {CAPTURE}/mine; }}; done"
    )
    loop = subprocess.Popen(["setpriv", "--reuid=agent", "--regid=agent", "--init-groups", "/bin/sh", "-c", squatter])
    try:
        time.sleep(0.3)
        _, done = run_collect(settings, baseline, work)
        assert done.returncode == 0, done.stderr.decode()
        assert record()["status"] == "captured" and (CAPTURE / "patch.diff").is_file()
        assert os.stat(CAPTURE).st_uid == 0 and not (CAPTURE / "mine").exists()
    finally:
        loop.kill()
        loop.wait()
        os.chmod(CAPTURE.parent, 0o755)
    settings(intake="patch", root=str(clean), baseline=baseline, graded=["src/**"], agent_user="agent")
    intake.apply()
    assert (clean / "src" / "new.py").read_text() == "new = True\n"


def test_leftovers_beside_the_graded_paths_are_never_read(settings, repositories):
    """A folder too deep for Git to walk, outside the graded paths, does not cost the agent its change."""
    work, _, baseline = repositories
    edit_as_agent(work)
    sh(
        "mkdir -p data/" + "/".join(["d"] * 1100) + " && head -c 2000000 /dev/urandom > data/big.bin",
        user="agent",
        cwd=work,
    )
    _, done = run_collect(settings, baseline, work, graded=["src/**", "nothing/here/**"])
    assert done.returncode == 0, done.stderr.decode()
    captured = record()
    assert captured["status"] == "captured" and captured["bytes"] > 3000
    patch = (CAPTURE / "patch.diff").read_bytes()
    assert b"src/new.py" in patch and b"data/" not in patch
    sh("rm -rf data", user="agent", cwd=work)


def test_a_repository_in_the_other_hash_format_is_captured(settings, agent):
    work = Path("/srv/agent-sha256")
    for folder in (work, CAPTURE):
        shutil.rmtree(folder, ignore_errors=True)
    (work / "src").mkdir(parents=True)
    (work / "src" / "a.py").write_text("x = 1\n")
    git("init", "-q", "-b", "main", "--object-format=sha256", ".", cwd=work)
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "start", cwd=work)
    baseline = git("rev-parse", "HEAD", cwd=work).decode().strip()
    assert len(baseline) == 64
    sh(f"chown -R agent:agent {work}")
    sh("echo 'x = 2' > src/a.py", user="agent", cwd=work)
    _, done = run_collect(settings, baseline, work)
    assert done.returncode == 0, done.stderr.decode()
    assert record()["status"] == "captured" and b"+x = 2" in (CAPTURE / "patch.diff").read_bytes()


def test_the_agent_may_be_named_by_number(settings, repositories):
    import pwd

    work, _, baseline = repositories
    edit_as_agent(work)
    _, done = run_collect(settings, baseline, work, agent_user=str(pwd.getpwnam("agent").pw_uid))
    assert done.returncode == 0, done.stderr.decode()
    assert record()["status"] == "captured" and record()["stopped"] == "user" and record()["bytes"] > 0


def test_a_tool_planted_on_the_agents_path_never_runs_as_root(settings, repositories):
    work, _, baseline = repositories
    edit_as_agent(work)
    marker = Path("/tmp/planted-ran-as")
    marker.unlink(missing_ok=True)
    planted = [Path("/usr/local/bin") / name for name in ("head", "wc", "id", "mkdir", "sha256sum", "cat", "tr")]
    try:
        for tool in planted:
            tool.write_text(f'#!/bin/sh\nid -u >> {marker}\nexec /usr/bin/{tool.name} "$@"\n')
            tool.chmod(0o755)
        _, done = run_collect(settings, baseline, work)
    finally:
        for tool in planted:
            tool.unlink(missing_ok=True)
    assert done.returncode == 0, done.stderr.decode()
    assert record()["status"] == "captured"
    ran_as = set(marker.read_text().split()) if marker.exists() else set()
    marker.unlink(missing_ok=True)
    assert "0" not in ran_as


def test_delivered_files_are_packed_with_the_agents_rights(settings, agent):
    """A root folder that is a link to something the agent cannot read delivers nothing."""
    vault, out = Path("/srv/vault"), Path("/srv/agent-out")
    for folder in (vault, out, CAPTURE):
        if folder.is_symlink():
            folder.unlink()
        shutil.rmtree(folder, ignore_errors=True)
    vault.mkdir(mode=0o700)
    (vault / "answer.txt").write_text("ROOT-ONLY\n")
    os.symlink(vault, out)
    try:
        captured = collect_files(settings, out, graded=["**"])
        assert captured["status"] == "captured" and captured["bytes"] == 0
        assert not (CAPTURE / "files.tar").exists()
    finally:
        out.unlink()
        shutil.rmtree(vault)


def test_a_hard_link_among_delivered_files_costs_nothing(settings, delivery, agent):
    os.link(delivery / "src" / "notes.txt", delivery / "src" / "aaa_first.txt")
    os.link(delivery / "src" / "main.py", delivery / "src" / "copy.py")
    collect_files(settings, delivery, exclude=["node_modules"])
    shutil.rmtree(delivery)
    delivered = intake.files()
    assert {"src/main.py", "src/copy.py", "src/deep/util.py"} <= set(delivered)
    assert delivered.read("src/copy.py") == b"print('main')\n"


def test_a_hard_link_to_a_file_that_is_not_graded_is_left_out_alone(settings, tmp_path):
    """An archive made without dereferencing hard links, as BusyBox tar makes it."""
    import io
    import tarfile

    target = Path("/srv/output")
    shutil.rmtree(target, ignore_errors=True)
    shutil.rmtree(CAPTURE, ignore_errors=True)
    CAPTURE.mkdir(parents=True)
    with tarfile.open(CAPTURE / "files.tar", "w") as archive:

        def add(name, data=None, link=None):
            member = tarfile.TarInfo(name)
            if link is not None:
                member.type, member.linkname = tarfile.LNKTYPE, link
                archive.addfile(member)
            else:
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))

        add("src/notes.txt", b"not graded\n")
        add("src/a.py", b"a = 1\n")
        add("src/main.py", link="src/notes.txt")
        add("src/twin.py", link="src/a.py")
        add("src/z.py", b"z = 1\n")
    data = (CAPTURE / "files.tar").read_bytes()
    (CAPTURE / "capture.json").write_text(
        json.dumps(
            {"status": "captured", "kind": "files", "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        )
    )
    settings(intake="files", root=str(target), graded=["src/*.py"])
    delivered = intake.files()
    assert list(delivered) == ["src/a.py", "src/twin.py", "src/z.py"]
    assert delivered.read("src/twin.py") == b"a = 1\n"


def test_a_planted_setting_does_not_run_when_the_grader_adds_its_own_files(settings, repositories, tmp_path):
    """After a session owned the tree, its repository's settings are the submission's."""
    from verifier_kit import Session

    _, clean, _ = repositories
    open_folder = Path("/tmp/planted-setting")
    open_folder.mkdir(mode=0o777, exist_ok=True)
    os.chmod(open_folder, 0o777)
    marker = open_folder / "ran-as"
    marker.unlink(missing_ok=True)
    hidden = tmp_path / "hidden.diff"
    hidden.write_text(
        "diff --git a/tests/test_hidden.py b/tests/test_hidden.py\nnew file mode 100644\n--- /dev/null\n"
        "+++ b/tests/test_hidden.py\n@@ -0,0 +1 @@\n+assert True\n"
    )
    with Session(clean) as run:
        planted = run(
            f"git config filter.x.smudge 'id -u > {marker}; cat' && git config filter.x.clean cat"
            " && echo '* filter=x' > .gitattributes",
            timeout=30,
        )
        assert planted.ok, planted.stderr
    intake.apply_patch(hidden, tree=clean)
    assert (clean / "tests" / "test_hidden.py").read_text() == "assert True\n"
    assert not marker.exists()
