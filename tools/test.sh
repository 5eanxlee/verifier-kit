#!/bin/sh
# Run the test suite as root in disposable containers, where the boundary tests may create users and kill
# processes. Extra arguments go to pytest.
#
# The suite runs in a container as Harbor starts one. The tests of sessions in namespaces then run in a
# container with the privileges that mode needs, which a task's tests/docker-compose.yaml grants its verifier.
set -eu
here=$(cd "$(dirname "$0")/.." && pwd)
docker build -q -t verifier-kit-test "$here/tests/boundary" >/dev/null
run() {
  docker run --rm --init --network none -e VERIFIER_KIT_TEST_CONTAINER=1 -e PYTHONDONTWRITEBYTECODE=1 \
    -v "$here:/repo:ro" -w /repo -e PYTHONPATH=/repo/src "$@"
}
privileged="--cap-add SYS_ADMIN --cap-add NET_ADMIN --security-opt apparmor=unconfined -e VERIFIER_KIT_TEST_NAMESPACES=1"
if [ $# -eq 0 ]; then
  run verifier-kit-test python -m pytest -p no:cacheprovider -q tests
  # shellcheck disable=SC2086
  run $privileged verifier-kit-test python -m pytest -p no:cacheprovider -q tests/boundary/test_namespaces.py tests/boundary/test_session.py
elif [ "${NAMESPACES:-0}" = 1 ]; then
  # shellcheck disable=SC2086
  run $privileged verifier-kit-test python -m pytest -p no:cacheprovider -q "$@"
else
  run verifier-kit-test python -m pytest -p no:cacheprovider -q "$@"
fi
