import os

import pytest

from verifier_kit import Fail, files


@pytest.fixture
def root(tmp_path):
    base = tmp_path / "root"
    (base / "sub").mkdir(parents=True)
    (base / "sub" / "plain.txt").write_text("plain")
    (tmp_path / "secret.txt").write_text("secret")
    os.symlink(tmp_path / "secret.txt", base / "link.txt")
    os.symlink(tmp_path, base / "outside")
    return base


def test_read_returns_regular_files_only(root):
    assert files.read(root, "sub/plain.txt") == b"plain"
    assert files.read(root, "link.txt") is None
    assert files.read(root, "outside/secret.txt") is None
    assert files.read(root, "missing.txt") is None
    os.mkfifo(root / "pipe")
    assert files.read(root, "pipe") is None


def test_read_refuses_paths_that_leave_the_root(root):
    for bad in ("../secret.txt", "/etc/passwd", ""):
        with pytest.raises(ValueError):
            files.read(root, bad)


def test_read_caps_the_size(root):
    (root / "big.bin").write_bytes(b"x" * 100)
    assert files.read(root, "big.bin", max_bytes=100) == b"x" * 100
    with pytest.raises(Fail, match="over the limit"):
        files.read(root, "big.bin", max_bytes=99)


def test_write_replaces_links_and_never_writes_through_them(root, tmp_path):
    files.write(root, "link.txt", b"mine")
    assert (tmp_path / "secret.txt").read_text() == "secret"
    assert not os.path.islink(root / "link.txt") and (root / "link.txt").read_text() == "mine"
    files.write(root, "outside/new.txt", b"inside")
    assert not (tmp_path / "new.txt").exists()
    assert os.path.isdir(root / "outside") and not os.path.islink(root / "outside")
    files.write(root, "a/b/c.sh", b"#!/bin/sh\n", mode=0o755)
    assert os.stat(root / "a" / "b" / "c.sh").st_mode & 0o777 == 0o755


def test_remove_takes_files_links_and_folders(root, tmp_path):
    files.remove(root, "outside")
    files.remove(root, "sub")
    files.remove(root, "never-there")
    assert tmp_path.exists() and (tmp_path / "secret.txt").exists()
    assert sorted(os.listdir(root)) == ["link.txt"]


def test_regular_files_lists_without_links_and_caps_the_count(root):
    assert [name for name, _ in files.regular_files(root)] == ["sub/plain.txt"]
    (root / "sub" / "more.txt").write_text("m")
    with pytest.raises(Fail, match="more than 1 files"):
        list(files.regular_files(root, max_files=1))


def test_copy_overlays_trusted_files(root, tmp_path):
    source = tmp_path / "source"
    (source / "sub").mkdir(parents=True)
    (source / "sub" / "plain.txt").write_text("restored")
    (source / "run.sh").write_text("#!/bin/sh\n")
    os.chmod(source / "run.sh", 0o755)
    os.unlink(root / "sub" / "plain.txt")
    os.symlink(tmp_path / "secret.txt", root / "sub" / "plain.txt")
    assert sorted(files.copy(source, root)) == ["run.sh", "sub/plain.txt"]
    assert (root / "sub" / "plain.txt").read_text() == "restored"
    assert (tmp_path / "secret.txt").read_text() == "secret"
    assert os.access(root / "run.sh", os.X_OK)


@pytest.mark.parametrize(
    ("path", "pattern", "expected"),
    [
        ("pkg/a.go", "pkg/**/*.go", True),
        ("pkg/x/y/a.go", "pkg/**/*.go", True),
        ("pkg/a.txt", "pkg/**/*.go", False),
        ("lib/x/y.py", "lib", True),
        ("lib", "lib", True),
        ("lib2/x", "lib", False),
        ("src/a.c", "src/*", True),
        ("src/s/a.c", "src/*", False),
        ("a/b", "**", True),
        ("x.py", "**/*.py", True),
        ("src", "src/**", False),
        ("a1.c", "a[0-9].c", True),
        ("ab.c", "a[!0-9].c", True),
        ("a/b.c", "a?b.c", False),
    ],
)
def test_patterns(path, pattern, expected):
    assert files.matches(path, [pattern]) is expected


def test_graded_means_matched_and_not_ignored():
    assert files.graded("src/a.py", ["src/**"], ["src/vendor/**"])
    assert not files.graded("src/vendor/a.py", ["src/**"], ["src/vendor/**"])
    assert not files.graded("docs/a.md", ["src/**"])


def test_a_name_with_a_newline_matches_like_any_other():
    assert files.matches("src/new\nline.py", ["src/**"]) and files.matches("src/new\nline.py", ["src"])


def test_a_file_where_an_ignored_folder_belongs_is_not_graded():
    assert files.reserved(("tests/hidden/**", "gen/*.py", "notes.md", "**/x")) == {"tests", "tests/hidden", "gen"}
    assert not files.graded("tests/hidden", ["**"], ["tests/hidden/**"])
    assert not files.graded("tests", ["**"], ["tests/hidden/**"])
    assert files.graded("tests/other.py", ["**"], ["tests/hidden/**"])
