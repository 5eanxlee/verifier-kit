# Contributing

## Setting up

The kit's runtime needs nothing but Python 3.12 or later. Development needs Docker, for the tests that exercise the
boundary, and [uv](https://docs.astral.sh/uv/) to build the wheel.

```bash
tools/test.sh                    # everything, as root in a disposable container
tools/test.sh tests/boundary -k cheat
python3 -m pytest tests/unit     # the tests that need no container
tools/build.sh                   # dist/verifier_kit-<version>-py3-none-any.whl
```

The boundary tests create users, kill processes by user and change file ownership, so they run only where
`VERIFIER_KIT_TEST_CONTAINER=1` says the container may be used up. `tools/test.sh` sets that.

`tools/test.sh` runs the suite in a container as Harbor starts one, then the tests of sessions in namespaces in a
second container with the privileges that mode needs. `NAMESPACES=1 tools/test.sh tests/boundary/test_namespaces.py`
runs chosen tests in the second kind.

## The documentation site

The site is built from `README.md`, `CHANGELOG.md`, `CONTRIBUTING.md` and `docs/` whenever `main` changes; nothing
generated is committed. `python3 tools/site.py site` writes the same source locally. `mcp/server.py` is the
documentation's MCP server, published with the site. It uses the standard library only, so that it runs from its
address without an install, and its tests are in `tests/unit/test_docs.py`.

## What belongs in the kit

A feature belongs here when tasks about different programs, in different languages, would use it unchanged, and when
more than one unrelated task needs it. Anything tied to one language, tool, protocol or file format belongs in the
task that needs it. When a task does not fit the kit, first ask whether the task should change: a grader that decides
a verdict inside the submission's process, or that punishes files it does not grade, is better fixed than served.

## Changes to the boundary

- Every guarantee has a test, and every attack in `tests/boundary/test_cheats.py` has a control that shows the attack
  succeeding without the boundary. A new defence comes with both.
- Prefer one mechanism that holds to several that might. If a property cannot be enforced, say so in
  `docs/concepts.md` under Limits; do not approximate it silently.
- A failure to set up or clean up the boundary must end the run without a reward, never as a 0.

## The vendored worker

`src/verifier_kit/_vendor/rewardkit` holds files taken unmodified from Harbor's rewardkit. Do not edit them. To move to a
newer upstream version, replace the files, update the commit and hashes in that folder's README, and run the whole
suite; `tests/unit/test_vendor.py` fails until the hashes match.

## Templates and versions

- Templates live in `src/verifier_kit/templates/`. When a release changes one that tasks take a copy of, keep the
  previous text under `templates/history/<previous version>/`, so that `verify update` can merge a task's edits.
- The version is in `src/verifier_kit/_version.py`. A release is the wheel `tools/build.sh` produces; the same source always
  gives the same bytes, and tasks are checked against that hash.
- A released version never changes: not its wheel, not its templates, not what its collect step writes. Any change
  to one of them is a new version, because `verify update` and the capture format go by the version number.
- Record every user-visible change in `CHANGELOG.md`.

## Style

- Code and documents describe what things do, in plain words. Keep comments short and about the code beside them.
- Errors a submission can cause derive from `Fail`; errors of the grader or the boundary derive from `Fault`.
- `ruff check` and `ruff format` with the settings in `pyproject.toml`.
