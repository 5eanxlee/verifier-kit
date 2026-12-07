"""The judge is shown copies of the submission's regular files and never follows its links."""

import os

from vision import judge


def test_links_in_the_submission_are_never_read_through(tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    (private / "reference.md").write_text("PRIVATE")
    work = tmp_path / "work"
    (work / "notes").mkdir(parents=True)
    (work / "answer.md").write_text("mine")
    (work / "notes" / "a.txt").write_text("a")
    os.symlink(private / "reference.md", work / "linked.md")
    os.symlink(private / "reference.md", work / "notes" / "leak.txt")
    os.symlink(private, work / "folder")
    shown = tmp_path / "shown"
    shown.mkdir()

    paths = judge._copies(
        [work / "answer.md", work / "linked.md", work / "notes", work / "folder" / "reference.md", work / "missing"],
        shown,
    )

    assert len(paths) == 5
    assert open(paths[0]).read() == "mine"
    assert not os.path.lexists(paths[1]) and not os.path.lexists(paths[3]) and not os.path.lexists(paths[4])
    assert sorted(os.listdir(paths[2])) == ["a.txt"]
    assert "PRIVATE" not in "".join(p.read_text() for p in shown.rglob("*") if p.is_file())
