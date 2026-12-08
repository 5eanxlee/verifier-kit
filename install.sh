#!/bin/sh
# Install verifier-kit into a dataset: <dataset>/internal/verifier-kit/ receives the released wheel, a launcher and the lint
# rules for `harbor lint`. The copy is never edited there; installing again replaces it.
#
#   install.sh <dataset root>
set -eu
here=$(cd "$(dirname "$0")" && pwd)
root=${1:?usage: install.sh <dataset root>}
[ -d "$root" ] || { echo "no folder $root" >&2; exit 2; }
version=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$here/src/verifier_kit/_version.py")
wheel="$here/dist/verifier_kit-$version-py3-none-any.whl"
[ -f "$wheel" ] || { echo "$wheel is missing: run tools/build.sh first" >&2; exit 1; }
target="$root/internal/verifier-kit"
rm -rf "$target"
mkdir -p "$target"
cp "$wheel" "$target/"
cat > "$target/verify" <<LAUNCHER
#!/bin/sh
# Runs the installed kit: verify init|sync|update|check <task folders>
here=\$(cd "\$(dirname "\$0")" && pwd)
exec env PYTHONPATH="\$here/verifier_kit-$version-py3-none-any.whl" python3 -m verifier_kit "\$@"
LAUNCHER
chmod +x "$target/verify"
cat > "$target/verifier_kit_rules.py" <<RULES
"""The kit's checks as rules for harbor lint; name this file under [metadata.harbor.lint] in dataset.toml."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).with_name("verifier_kit-$version-py3-none-any.whl")))

from verifier_kit.lint import *  # noqa: E402, F403
RULES
cat > "$target/README.md" <<README
# verifier-kit

An installed copy of verifier-kit $version (wheel SHA-256 $( (sha256sum "$wheel" 2>/dev/null || shasum -a 256 "$wheel") | cut -d' ' -f1)). It is never
edited here and is replaced by installing again.

\`\`\`bash
internal/verifier-kit/verify init tasks/<task>      # add the kit to a task that declares [metadata.verifier-kit]
internal/verifier-kit/verify sync tasks/<task>      # regenerate after changing the settings
internal/verifier-kit/verify update tasks           # move every task to this version
internal/verifier-kit/verify check tasks            # report departures from the kit's rules
\`\`\`

To run the same checks from \`harbor lint\`, add to \`dataset.toml\`:

\`\`\`toml
[metadata.harbor.lint]
rules = ["internal/verifier-kit/verifier_kit_rules.py"]
\`\`\`
README
echo "installed verifier-kit $version in $target"
