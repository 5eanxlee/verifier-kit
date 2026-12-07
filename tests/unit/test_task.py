import json
import shutil

import pytest

from vision import __version__, check
from vision import task as tasks

TOML = """\
schema_version = "1.3"

[task]
name = "example/sums"

[metadata.vision]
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
    assert (folder / "tests" / "vision" / wheel.name).read_bytes() == wheel.read_bytes()
    assert tasks.manifest(folder) == {
        "vision": __version__,
        "wheel": wheel.name,
        "sha256": tasks.sha256(wheel),
        "templates": {"tests/test.sh": __version__},
    }
    assert (folder / "tests" / "test.sh").stat().st_mode & 0o111
    assert json.loads((folder / "tests" / "vision.json").read_text())["agent_user"] == "agent"
    assert "[[verifier.collect]]" in (folder / "task.toml").read_text()
    assert "python3 -m vision selfcheck --image" in (folder / "tests" / "Dockerfile").read_text()
    assert any("starter tests/grader.py" in note for note in notes)
    assert tasks.sync(folder) == []
    assert check.run(folder) == []


def test_sync_follows_the_settings_and_is_idempotent(folder, wheel):
    tasks.init(folder, wheel)
    text = (folder / "task.toml").read_text().replace('graded = ["src/**"]', 'graded = ["lib/**"]')
    (folder / "task.toml").write_text(text)
    assert [found.rule for found in check.run(folder)] == ["vision/in-sync", "vision/in-sync"]
    assert sorted(tasks.sync(folder)) == ["task.toml", "tests/vision.json"]
    assert (folder / "task.toml").read_text().count("# vision:begin") == 1
    assert ":(glob)lib/**" in (folder / "task.toml").read_text()
    assert tasks.sync(folder) == []


def test_a_task_with_its_own_collect_hook_or_artifacts_is_told_what_to_change(folder, wheel):
    (folder / "task.toml").write_text(TOML + '\n[[verifier.collect]]\ncommand = "true"\n')
    with pytest.raises(tasks.TaskError, match="remove the task's own"):
        tasks.init(folder, wheel)
    assert not (folder / "tests" / "vision").exists() and not (folder / "tests" / "test.sh").exists()
    (folder / "task.toml").write_text('artifacts = ["/app/out"]\n' + TOML)
    with pytest.raises(tasks.TaskError, match=r"\[\[artifacts\]\] tables"):
        tasks.init(folder, wheel)


def test_check_reports_each_departure(folder, wheel):
    tasks.init(folder, wheel)
    (folder / "tests" / "extra.sh").write_text("setpriv --reuid=9000 ./run\necho 1 > /logs/verifier/reward.txt\n")
    (folder / "tests" / "old.py").write_text("import subprocess\nsubprocess.run(['./run'], user=1001)\nuser = 'x'\n")
    (folder / "tests" / "grader.py").write_text("print('no kit here')\n")
    (folder / "tests" / "vision" / wheel.name).write_bytes(b"tampered")
    found = {(item.rule, item.file, item.line) for item in check.run(folder)}
    assert found == {
        ("vision/installed", tasks.MANIFEST, None),
        ("vision/no-privilege-code", "tests/extra.sh", 1),
        ("vision/no-privilege-code", "tests/old.py", 2),
        ("vision/reward-written-by-kit", "tests/extra.sh", 2),
        ("vision/entry-point", "tests/test.sh", None),
    }
    plain = folder.parent / "plain"
    shutil.copytree(folder, plain)
    (plain / "task.toml").write_text('[task]\nname = "x"\n')
    assert check.run(plain) == []


def test_update_replaces_untouched_templates_and_merges_edited_ones(folder, wheel, monkeypatch):
    tasks.init(folder, wheel)
    old = "#!/bin/sh\n# entry\nexec python3 -I /tests/grader.py\n"
    new = "#!/bin/sh\n# entry point\nexec python3 -I /tests/grader.py\n"
    record = tasks.manifest(folder)
    record.update(vision="0.9.0", templates={"tests/test.sh": "0.9.0"})
    (folder / tasks.MANIFEST).write_text(json.dumps(record))
    monkeypatch.setattr(tasks, "template", lambda name, version=None: {None: new, "0.9.0": old}.get(version, new))

    (folder / "tests" / "test.sh").write_text(old)
    notes, conflicts = tasks.update(folder, wheel)
    assert conflicts == [] and "replaced tests/test.sh" in notes and (folder / "tests" / "test.sh").read_text() == new
    assert tasks.manifest(folder)["vision"] == __version__

    record["vision"] = "0.9.0"
    (folder / tasks.MANIFEST).write_text(json.dumps(record))
    (folder / "tests" / "test.sh").write_text(old + "echo task-step\n")
    notes, conflicts = tasks.update(folder, wheel)
    assert conflicts == [] and (folder / "tests" / "test.sh").read_text() == new + "echo task-step\n"

    record["vision"] = "0.9.0"
    (folder / tasks.MANIFEST).write_text(json.dumps(record))
    (folder / "tests" / "test.sh").write_text(old.replace("# entry", "# my own words"))
    notes, conflicts = tasks.update(folder, wheel)
    assert conflicts == ["tests/test.sh"] and (folder / "tests" / "test.sh.vision-new").read_text() == new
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
