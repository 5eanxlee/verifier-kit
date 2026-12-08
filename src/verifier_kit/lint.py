"""The kit's checks as rules for ``harbor lint``.

Name this module's rules in a dataset's ``dataset.toml``, through a small file
that imports them::

    # lint/verifier_kit_rules.py
    from verifier_kit.lint import *

    [metadata.harbor.lint]
    rules = ["lint/verifier_kit_rules.py"]
"""

from __future__ import annotations

from pathlib import Path

from harbor.lint.rules import Finding, Location, rule

from verifier_kit import check

__all__ = []


def _register(spec: check.Rule) -> None:
    def function(task: Path) -> list[Finding]:
        if not check._uses_kit(Path(task)):
            return []
        return [
            Finding(message=found.message, location=Location(file=found.file, line=found.line) if found.file else None)
            for found in spec.function(Path(task))
        ]

    name = spec.name.split("/", 1)[1].replace("-", "_")
    function.__name__ = name
    globals()[name] = rule(name=spec.name, description=spec.description)(function)
    __all__.append(name)


for _spec in check.RULES:
    _register(_spec)
