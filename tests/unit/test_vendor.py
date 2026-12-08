"""The vendored worker must stay byte for byte what its README records."""

import hashlib
import re
from pathlib import Path

import verifier_kit

VENDOR = Path(verifier_kit.__file__).parent / "_vendor" / "rewardkit"


def test_vendored_files_match_their_recorded_hashes():
    recorded = dict(re.findall(r"\| `([\w.]+)` \| `([0-9a-f]{64})` \|", (VENDOR / "README.md").read_text()))
    assert sorted(recorded) == ["_worker_bootstrap.py", "_worker_cleanup.py", "sandbox.py"]
    for name, digest in recorded.items():
        assert hashlib.sha256((VENDOR / name).read_bytes()).hexdigest() == digest, name
    assert "Apache License" in (VENDOR / "LICENSE").read_text()
