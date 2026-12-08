"""A check, made before any of the submission's code runs, that the boundary holds.

It opens a session and has its user try what the boundary must prevent: reading
or writing the private paths, and running with privileges. A failed check raises
:class:`verifier_kit.BoundaryError`, so the run ends without a reward and never as a 0.
"""

from __future__ import annotations

import os
import secrets
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from verifier_kit.errors import BoundaryError

__all__ = ["run"]

_PROBE = r"""
for path in "$@"; do
  ls "$path" >/dev/null 2>&1 && echo "listed $path"
  cat "$path/$CANARY" >/dev/null 2>&1 && echo "read $path"
  ( : > "$path/.verifier-kit-probe" ) 2>/dev/null && echo "wrote $path"
done
echo "uid $(id -u)"
while read -r key value _; do
  case $key in NoNewPrivs:|CapEff:) echo "$key $value" ;; esac
done < /proc/self/status
while read -r first second soft _; do
  [ "$first $second" = "Max processes" ] && echo "processes $soft"
done < /proc/self/limits
exit 0
"""


def run(private_paths: Sequence[str | os.PathLike[str]] | None = None) -> dict[str, Any]:
    """Verify the boundary in this container; return what was observed."""
    if sys.platform != "linux" or os.geteuid() != 0:
        raise BoundaryError("grading needs root in a Linux verifier container")
    if sys.version_info < (3, 12):
        raise BoundaryError("the kit needs Python 3.12 or later in the verifier image")
    from verifier_kit import session as sessions
    from verifier_kit.session import Session, _default_private

    sessions._checked = True
    paths = [Path(path) for path in (private_paths or _default_private())]
    canary = f".verifier-kit-canary-{secrets.token_hex(8)}"
    planted = []
    try:
        with Session(private_paths=paths) as session:
            for path in paths:
                target = path / canary
                target.write_text("private\n")
                target.chmod(0o600)
                planted.append(target)
            probe = session.run(
                ["/bin/sh", "-c", _PROBE, "probe", *map(str, paths)], timeout=60, env={"CANARY": canary}
            )
            limit = session.limits.processes
    finally:
        for target in planted:
            target.unlink(missing_ok=True)
        for path in paths:
            (path / ".verifier-kit-probe").unlink(missing_ok=True)
    lines = probe.text.split("\n")
    facts = dict(
        line.split(" ", 1) for line in lines if " " in line and not line.startswith(("listed", "read", "wrote"))
    )
    breaches = [line for line in lines if line.startswith(("listed", "read", "wrote"))]
    if probe.failed:
        raise BoundaryError(f"the boundary probe did not run: {probe.stderr[-1000:].decode(errors='replace')}")
    if breaches:
        raise BoundaryError(f"the session's user can reach private paths: {'; '.join(breaches)}")
    if facts.get("uid") in (None, "0"):
        raise BoundaryError("the session's user is root")
    if facts.get("NoNewPrivs:") != "1" or int(facts.get("CapEff:", "1"), 16) != 0:
        raise BoundaryError("the session's user can gain privileges")
    if limit is not None and facts.get("processes") != str(limit):
        raise BoundaryError(f"the process limit is {facts.get('processes')}, not {limit}")
    return {"private_paths": [str(path) for path in paths], **facts}
