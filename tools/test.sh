#!/bin/sh
# Run the whole test suite as root in a disposable container, where the boundary tests may create users and
# kill processes. Extra arguments go to pytest.
set -eu
here=$(cd "$(dirname "$0")/.." && pwd)
docker build -q -t verifier-kit-test "$here/tests/boundary" >/dev/null
exec docker run --rm --init --network none -e VERIFIER_KIT_TEST_CONTAINER=1 -e PYTHONDONTWRITEBYTECODE=1 \
  -v "$here:/repo:ro" -w /repo -e PYTHONPATH=/repo/src verifier-kit-test \
  python -m pytest -p no:cacheprovider -q "${@:-tests}"
