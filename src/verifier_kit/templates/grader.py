"""Grades the task. Replace the body of main() with the task's own checks."""

from verifier_kit import Session, grade, intake, outcome


def main() -> None:
    tree = intake.apply()
    with Session(tree) as run:
        build = run("true", timeout=600)
        outcome.check("builds", build.ok, build.stderr[-2000:].decode(errors="replace"))
    outcome.decide()


grade(main)
