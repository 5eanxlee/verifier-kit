"""Grades the sums example: row_sums must give the right totals for rows the agent never saw."""

import json

from verifier_kit import Session, grade, intake, outcome

CASES = {
    "mixed rows": [[1, 2], [], [-3, 1]],
    "one row": [[5]],
    "no rows": [],
    "fractions": [[0.5, 0.25], [1.5]],
}
DRIVER = "import json, sys\nfrom sums import row_sums\nprint(json.dumps(row_sums(json.load(sys.stdin))))\n"


def main() -> None:
    tree = intake.apply()
    with Session(tree, owner="root") as run:
        for name, rows in CASES.items():
            result = run(["python3", "-c", DRIVER], stdin=json.dumps(rows).encode(), timeout=30)
            try:
                observed = json.loads(result.stdout) if result.ok else None
            except ValueError:
                observed = None
            outcome.check(name, observed == [sum(row) for row in rows], result.stderr[-500:].decode(errors="replace"))
    outcome.decide()


grade(main)
