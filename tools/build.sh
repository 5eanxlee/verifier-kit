#!/bin/sh
# Build the wheel into dist/. The same source always gives the same bytes, so a release has one hash.
set -eu
cd "$(dirname "$0")/.."
rm -rf dist
SOURCE_DATE_EPOCH=1767225600 uv build --wheel --out-dir dist
sha256sum dist/*.whl 2>/dev/null || shasum -a 256 dist/*.whl
# The example task carries the wheel just built.
PYTHONPATH=src python3 -m verifier_kit init examples/sums --wheel "dist/verifier_kit-$(PYTHONPATH=src python3 -m verifier_kit version)-py3-none-any.whl"
