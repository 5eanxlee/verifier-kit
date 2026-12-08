"""The ``verify`` command: ``python3 -m verifier_kit <command>``."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from verifier_kit._version import __version__


def _tasks(paths: list[str]) -> list[Path]:
    """Expand each path into task folders: a task, or a folder of tasks."""
    found = []
    for raw in paths:
        path = Path(raw)
        if (path / "task.toml").is_file():
            found.append(path)
        elif path.is_dir():
            found.extend(sorted(child for child in path.iterdir() if (child / "task.toml").is_file()))
        else:
            raise SystemExit(f"verify: {raw} is not a task folder or a folder of tasks")
    return found


def _selfcheck(image: bool) -> int:
    from verifier_kit.errors import BoundaryError

    if image:
        problems = []
        if sys.version_info < (3, 12):
            problems.append(f"Python {sys.version.split()[0]} is older than 3.12")
        if not os.access("/bin/sh", os.X_OK):
            problems.append("/bin/sh is missing")
        if sys.executable.startswith("/root/") or not os.stat(sys.executable).st_mode & 0o001:
            problems.append(f"{sys.executable} cannot be run by other users")
        try:
            import verifier_kit.session  # noqa: F401
        except Exception as exc:
            problems.append(f"the kit does not import: {exc}")
        for problem in problems:
            print(f"verify: {problem}", file=sys.stderr)
        if not problems:
            print(f"verifier-kit {__version__} is installed")
        return 1 if problems else 0
    from verifier_kit import selfcheck

    try:
        facts = selfcheck.run()
    except BoundaryError as exc:
        print(f"verify: the boundary does not hold: {exc}", file=sys.stderr)
        return 2
    print(f"verifier-kit {__version__}: the boundary holds ({facts})")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="verify", description="A grading kit for agent tasks that run on Harbor.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("version", help="print the kit's version")
    for name, text in (
        ("init", "add the kit to tasks that declare [metadata.verifier-kit]"),
        ("sync", "rewrite the generated parts of tasks from their settings"),
        ("update", "move tasks to this version of the kit, merging templates"),
        ("check", "report where tasks depart from the kit's rules"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("paths", nargs="+", help="task folders, or folders of tasks")
        if name in ("init", "update"):
            command.add_argument("--wheel", type=Path, help="the kit wheel to install, when not running from one")
    capture = commands.add_parser("capture", help="write a capture folder from work that is already at hand")
    capture.add_argument("task", type=Path, help="the task folder whose settings apply")
    capture.add_argument("source", type=Path, help="a patch file, or the delivered file or folder")
    capture.add_argument("out", type=Path, help="the folder to write, which the grader reads as the capture folder")
    selfcheck = commands.add_parser("selfcheck", help="verify the boundary in this container")
    selfcheck.add_argument("--image", action="store_true", help="only check that the image can run the kit")
    options = parser.parse_args(argv)

    if options.command == "version":
        print(__version__)
        return 0
    if options.command == "selfcheck":
        return _selfcheck(options.image)

    from verifier_kit import check, config
    from verifier_kit import task as tasks

    if options.command == "capture":
        try:
            tasks.capture(options.task, options.source, options.out)
        except (tasks.TaskError, config.ConfigError, OSError) as exc:
            print(f"verify: {exc}", file=sys.stderr)
            return 1
        print(f"wrote {options.out}")
        return 0

    status = 0
    for folder in _tasks(options.paths):
        try:
            if options.command == "init":
                for note in tasks.init(folder, options.wheel):
                    print(f"{folder}: {note}")
            elif options.command == "sync":
                changed = tasks.sync(folder)
                print(f"{folder}: " + (", ".join(changed) if changed else "already in step"))
            elif options.command == "update":
                notes, conflicts = tasks.update(folder, options.wheel)
                for note in notes:
                    print(f"{folder}: {note}")
                for name in conflicts:
                    print(
                        f"{folder}: CONFLICT in {name}; the kit's version is in {name}.verifier-kit-new",
                        file=sys.stderr,
                    )
                    status = 1
            else:
                for found in check.run(folder):
                    where = f"{found.file}:{found.line}" if found.line else (found.file or "")
                    print(f"{folder}/{where}: [{found.rule}] {found.message}")
                    status = 1
        except (tasks.TaskError, config.ConfigError) as exc:
            print(f"{folder}: {exc}", file=sys.stderr)
            status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
