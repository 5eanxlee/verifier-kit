import json
import shutil

import pytest

from verifier_kit import __version__, check
from verifier_kit import task as tasks

TOML = """\
schema_version = "1.3"

[task]
name = "example/sums"

[metadata.verifier-kit]
intake = "patch"
root = "/app"
baseline = "0123abc"
graded = ["src/**"]

[verifier]
user = "root"
environment_mode = "separate"

[agent]
user = "agent"
"""


@pytest.fixture
def wheel(tmp_path, monkeypatch):
    path = tmp_path / "dist" / tasks.wheel_name()
    path.parent.mkdir()
    path.write_bytes(b"not really a wheel")
    monkeypatch.setattr(tasks, "own_wheel", lambda: path)
    return path


@pytest.fixture
def folder(tmp_path):
    task = tmp_path / "sums"
    (task / "tests").mkdir(parents=True)
    (task / "task.toml").write_text(TOML)
    (task / "tests" / "Dockerfile").write_text("FROM python:3.12-slim\n")
    return task


def test_init_adds_the_kit_and_generates_everything(folder, wheel):
    notes = tasks.init(folder, wheel)
    assert (folder / "tests" / "verifier-kit" / wheel.name).read_bytes() == wheel.read_bytes()
    assert tasks.manifest(folder) == {
        "verifier-kit": __version__,
        "wheel": wheel.name,
        "sha256": tasks.sha256(wheel),
        "templates": {"tests/test.sh": __version__},
    }
    assert (folder / "tests" / "test.sh").stat().st_mode & 0o111
    assert json.loads((folder / "tests" / "verifier-kit.json").read_text())["agent_user"] == "agent"
    assert "[[verifier.collect]]" in (folder / "task.toml").read_text()
    assert "python3 -m verifier_kit selfcheck --image" in (folder / "tests" / "Dockerfile").read_text()
    assert any("starter tests/grader.py" in note for note in notes)
    assert tasks.sync(folder) == []
    assert check.run(folder) == []


def test_the_graders_settings_carry_a_deadline_below_the_verifiers_time_limit(folder, wheel):
    tasks.init(folder, wheel)
    assert json.loads((folder / "tests" / "verifier-kit.json").read_text())["deadline_sec"] == 540
    toml = (folder / "task.toml").read_text()
    (folder / "task.toml").write_text(toml.replace("[verifier]\n", "[verifier]\ntimeout_sec = 1800.0\n", 1))
    tasks.sync(folder)
    settings = json.loads((folder / "tests" / "verifier-kit.json").read_text())
    assert settings["deadline_sec"] == 1740 and settings["on_deadline"] == "zero"


def test_sync_follows_the_settings_and_is_idempotent(folder, wheel):
    tasks.init(folder, wheel)
    text = (folder / "task.toml").read_text().replace('graded = ["src/**"]', 'graded = ["lib/**"]')
    (folder / "task.toml").write_text(text)
    assert [found.rule for found in check.run(folder)] == ["verifier-kit/in-sync", "verifier-kit/in-sync"]
    assert sorted(tasks.sync(folder)) == ["task.toml", "tests/verifier-kit.json"]
    assert (folder / "task.toml").read_text().count("# verifier-kit:begin") == 1
    assert ":(glob)lib/**" in (folder / "task.toml").read_text()
    assert tasks.sync(folder) == []


def test_a_task_with_its_own_collect_hook_or_artifacts_is_told_what_to_change(folder, wheel):
    (folder / "task.toml").write_text(TOML + '\n[[verifier.collect]]\ncommand = "true"\n')
    with pytest.raises(tasks.TaskError, match="remove the task's own"):
        tasks.init(folder, wheel)
    assert not (folder / "tests" / "verifier-kit").exists() and not (folder / "tests" / "test.sh").exists()
    (folder / "task.toml").write_text('artifacts = ["/app/out"]\n' + TOML)
    with pytest.raises(tasks.TaskError, match=r"\[\[artifacts\]\] tables"):
        tasks.init(folder, wheel)


def test_check_reports_each_departure(folder, wheel):
    tasks.init(folder, wheel)
    (folder / "tests" / "extra.sh").write_text("setpriv --reuid=9000 ./run\necho 1 > /logs/verifier/reward.txt\n")
    (folder / "tests" / "old.py").write_text("import subprocess\nsubprocess.run(['./run'], user=1001)\nuser = 'x'\n")
    (folder / "tests" / "grader.py").write_text("print('no kit here')\n")
    (folder / "tests" / "verifier-kit" / wheel.name).write_bytes(b"tampered")
    found = {(item.rule, item.file, item.line) for item in check.run(folder)}
    assert found == {
        ("verifier-kit/installed", tasks.MANIFEST, None),
        ("verifier-kit/no-privilege-code", "tests/extra.sh", 1),
        ("verifier-kit/no-privilege-code", "tests/old.py", 2),
        ("verifier-kit/reward-written-by-kit", "tests/extra.sh", 2),
        ("verifier-kit/entry-point", "tests/test.sh", None),
    }
    plain = folder.parent / "plain"
    shutil.copytree(folder, plain)
    (plain / "task.toml").write_text('[task]\nname = "x"\n')
    assert check.run(plain) == []


def test_a_test_script_that_never_reaches_the_grader_is_reported(folder, wheel):
    """A task moved to the kit can keep an entry point that still runs its old grader."""
    tests = folder / "tests"
    tests.mkdir(exist_ok=True)
    (tests / "test.sh").write_text("#!/bin/sh\n# grader.py comes later\nexec python3 /tests/oracle.py\n")
    (tests / "oracle.py").write_text("print('the old grader')\n")
    notes = tasks.init(folder, wheel)
    assert any("does not run tests/grader.py" in note for note in notes)
    assert [(item.rule, item.file) for item in check.run(folder)] == [("verifier-kit/entry-point", "tests/test.sh")]

    (tests / "test.sh").write_text("#!/bin/sh\nexec /tests/run.sh\n")
    (tests / "run.sh").write_text("#!/bin/sh\nexec python3 -E -s /tests/main.py\n")
    (tests / "main.py").write_text("import grader  # noqa: F401\n")
    assert check.run(folder) == []


def test_privilege_code_is_looked_for_where_grading_runs(folder, wheel):
    tasks.init(folder, wheel)
    tests = folder / "tests"
    (tests / "Dockerfile").write_text(
        (tests / "Dockerfile").read_text() + "RUN setpriv --reuid=9999 --regid=9999 --clear-groups make warm\n"
    )
    (tests / "notes.md").write_text("Start it with sudo, or su - postgres.\n")
    assert check.run(folder) == []
    (tests / "db.sh").write_text('su postgres -c "pg_ctl start"\nsu postgres -s /bin/sh -c "psql -l"\n')
    (tests / "deploy.py").write_text(
        'SU = "/bin/su"\nresult = "issue"\nLANGUAGES = [("su", "Sundanese"), ("sv", "Swedish")]\n'
        'subprocess.run(["su", "nobody", "-c", command])\n'
    )
    found = {(item.file, item.line) for item in check.run(folder)}
    assert found == {("tests/db.sh", 1), ("tests/db.sh", 2), ("tests/deploy.py", 1), ("tests/deploy.py", 4)}


def test_a_task_that_asks_for_namespaces_gets_the_verifiers_compose_file(folder, wheel):
    tasks.init(folder, wheel)
    compose = folder / "tests" / "docker-compose.yaml"
    assert not compose.exists() and check.run(folder) == []
    toml = folder / "task.toml"
    toml.write_text(toml.read_text().replace('intake = "patch"', 'intake = "patch"\nisolation = "namespaces"'))
    assert {item.rule for item in check.run(folder)} == {"verifier-kit/in-sync", "verifier-kit/isolation"}
    assert "tests/docker-compose.yaml" in tasks.sync(folder) and check.run(folder) == []
    assert all(word in compose.read_text() for word in ("SYS_ADMIN", "NET_ADMIN", "apparmor:unconfined"))

    # A compose file of the task's own is left alone, and is asked for the same privileges.
    compose.write_text("services:\n  main:\n    cap_add:\n      - SYS_ADMIN\n  db:\n    image: postgres\n")
    assert tasks.sync(folder) == [] and [item.rule for item in check.run(folder)] == ["verifier-kit/isolation"]
    compose.write_text(compose.read_text() + "  # NET_ADMIN and apparmor:unconfined are still missing\n")
    assert [item.rule for item in check.run(folder)] == ["verifier-kit/isolation"]
    compose.write_text("services:\n  main:\n    privileged: true\n")
    assert check.run(folder) == []

    # Without the setting, the generated file has no reason to stay.
    compose.unlink()
    tasks.sync(folder)
    toml.write_text(toml.read_text().replace('isolation = "namespaces"\n', ""))
    tasks.sync(folder)
    assert [(item.rule, item.file) for item in check.run(folder)] == [
        ("verifier-kit/isolation", "tests/docker-compose.yaml")
    ]


def test_update_replaces_untouched_templates_and_merges_edited_ones(folder, wheel, monkeypatch):
    tasks.init(folder, wheel)
    old = "#!/bin/sh\n# entry\nexec python3 -I /tests/grader.py\n"
    new = "#!/bin/sh\n# entry point\nexec python3 -I /tests/grader.py\n"
    record = tasks.manifest(folder)
    record.update({"verifier-kit": "0.9.0", "templates": {"tests/test.sh": "0.9.0"}})
    (folder / tasks.MANIFEST).write_text(json.dumps(record))
    monkeypatch.setattr(tasks, "template", lambda name, version=None: {None: new, "0.9.0": old}.get(version, new))

    (folder / "tests" / "test.sh").write_text(old)
    notes, conflicts = tasks.update(folder, wheel)
    assert conflicts == [] and "replaced tests/test.sh" in notes and (folder / "tests" / "test.sh").read_text() == new
    assert tasks.manifest(folder)["verifier-kit"] == __version__

    record["verifier-kit"] = "0.9.0"
    (folder / tasks.MANIFEST).write_text(json.dumps(record))
    (folder / "tests" / "test.sh").write_text(old + "echo task-step\n")
    notes, conflicts = tasks.update(folder, wheel)
    assert conflicts == [] and (folder / "tests" / "test.sh").read_text() == new + "echo task-step\n"

    record["verifier-kit"] = "0.9.0"
    (folder / tasks.MANIFEST).write_text(json.dumps(record))
    (folder / "tests" / "test.sh").write_text(old.replace("# entry", "# my own words"))
    notes, conflicts = tasks.update(folder, wheel)
    assert conflicts == ["tests/test.sh"] and (folder / "tests" / "test.sh.verifier-kit-new").read_text() == new
    assert "# my own words" in (folder / "tests" / "test.sh").read_text()


def test_an_artifact_entry_for_the_delivered_root_must_go(folder, wheel):
    text = TOML.replace('intake = "patch"', 'intake = "files"').replace('baseline = "0123abc"\n', "")
    (folder / "task.toml").write_text(
        text.replace('root = "/app"', 'root = "/app/out"') + '\n[[artifacts]]\nsource = "/app/out"\n'
    )
    with pytest.raises(tasks.TaskError, match="remove it"):
        tasks.init(folder, wheel)


def test_capture_writes_what_the_collect_step_would(folder, wheel, tmp_path):
    work = tmp_path / "work"
    (work / "src").mkdir(parents=True)
    (work / "src" / "a.py").write_text("a = 1\n")
    (work / "notes.txt").write_text("not graded\n")
    text = TOML.replace('intake = "patch"', 'intake = "files"').replace('baseline = "0123abc"\n', "")
    (folder / "task.toml").write_text(text)
    out = tmp_path / "capture"
    tasks.capture(folder, work, out)
    record = json.loads((out / "capture.json").read_text())
    assert (record["kind"], record["status"], record["files"]) == ("files", "captured", 1)
    assert record["bytes"] == (out / "files.tar").stat().st_size and record["sha256"] == tasks.sha256(out / "files.tar")
    import tarfile

    assert tarfile.open(out / "files.tar").getnames() == ["src/a.py"]

    (folder / "task.toml").write_text(TOML)
    patch = tmp_path / "change.patch"
    patch.write_text("diff --git a/src/a b/src/a\n")
    tasks.capture(folder, patch, out)
    record = json.loads((out / "capture.json").read_text())
    assert record["kind"] == "patch" and (out / "patch.diff").read_bytes() == patch.read_bytes()


def test_a_task_that_declares_the_collected_folder_itself_keeps_its_entry(folder, wheel):
    (folder / "task.toml").write_text(TOML + '\n[[artifacts]]\nsource = "/logs/artifacts"\nexclude = ["*.tmp"]\n')
    tasks.init(folder, wheel)
    import tomllib

    document = tomllib.loads((folder / "task.toml").read_text())
    assert document["artifacts"] == [{"source": "/logs/artifacts", "exclude": ["*.tmp"]}]
    assert check.run(folder) == []


EARLIER_BLOCK = (
    "# vision:begin (generated by `vision sync` from [metadata.vision]; do not edit)\n"
    "[[verifier.collect]]\nuser = \"root\"\ntimeout_sec = 300.0\ncommand = '''\nold\n'''\n\n"
    '[[artifacts]]\nsource = "/logs/artifacts"\n# vision:end\n'
)
EARLIER_INSTALL = (
    "# vision:begin install (generated by `vision sync`; do not edit)\n"
    "COPY vision/vision-1.1.0-py3-none-any.whl /opt/vision/\nRUN python3 -m vision selfcheck --image\n"
    "# vision:end install\n"
)


@pytest.fixture
def earlier(tmp_path):
    """A task as Vision 1.1.0, the kit under its earlier name, left it."""
    task = tmp_path / "earlier"
    tests = task / "tests"
    (tests / "vision").mkdir(parents=True)
    (task / "task.toml").write_text(TOML.replace("[metadata.verifier-kit]", "[metadata.vision]") + "\n" + EARLIER_BLOCK)
    (tests / "vision" / "vision-1.1.0-py3-none-any.whl").write_bytes(b"the earlier wheel")
    (tests / "vision" / "manifest.json").write_text(
        json.dumps(
            {"vision": "1.1.0", "wheel": "vision-1.1.0-py3-none-any.whl", "templates": {"tests/test.sh": "1.1.0"}}
        )
    )
    (tests / "vision.json").write_text("{}\n")
    (tests / "test.sh").write_text(tasks.template("test.sh", "1.1.0"))
    (tests / "grader.py").write_text(
        "from vision import Session, grade, outcome\n\n\ngrade(lambda: outcome.decide(passed=True))\n"
    )
    (tests / "helper.py").write_text('import vision\n\nSETTINGS = "/tests/vision.json"\nerror = vision.Fault\n')
    (tests / "Dockerfile").write_text(
        "FROM python:3.12-slim\n" + EARLIER_INSTALL + "COPY test.sh grader.py helper.py vision.json /tests/\n"
    )
    return task


def test_update_moves_a_task_from_the_kits_earlier_name(earlier, wheel):
    assert [(item.rule, "verify update" in item.message) for item in check.run(earlier)] == [
        ("verifier-kit/in-sync", True)
    ]
    notes, conflicts = tasks.update(earlier, wheel)
    assert conflicts == [] and f"moved from 1.1.0 to {__version__}" in notes
    tests = earlier / "tests"
    assert sorted(path.name for path in tests.iterdir()) == [
        "Dockerfile",
        "grader.py",
        "helper.py",
        "test.sh",
        "verifier-kit",
        "verifier-kit.json",
    ]
    assert sorted(path.name for path in (tests / "verifier-kit").iterdir()) == ["manifest.json", wheel.name]
    toml = (earlier / "task.toml").read_text()
    assert "[metadata.verifier-kit]" in toml and "vision" not in toml and toml.count("[[verifier.collect]]") == 1
    dockerfile = (tests / "Dockerfile").read_text()
    assert "vision" not in dockerfile and "COPY test.sh grader.py helper.py verifier-kit.json /tests/" in dockerfile
    assert (tests / "grader.py").read_text().startswith("from verifier_kit import Session, grade, outcome\n")
    assert (tests / "helper.py").read_text() == (
        'import verifier_kit\n\nSETTINGS = "/tests/verifier-kit.json"\nerror = verifier_kit.Fault\n'
    )
    assert (tests / "test.sh").read_text() == tasks.template("test.sh")
    assert check.run(earlier) == []
    assert tasks.update(earlier, wheel) == ([], [])


def test_a_module_of_the_tasks_own_named_like_the_earlier_kit_is_left_alone(earlier, wheel):
    (earlier / "tests" / "vision.py").write_text("answer = 1\n")
    notes, _ = tasks.update(earlier, wheel)
    assert any("rename the kit's imports by hand" in note for note in notes)
    assert (earlier / "tests" / "grader.py").read_text().startswith("from vision import")
