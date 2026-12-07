#!/bin/sh
# Install Vision into a dataset: <dataset>/internal/vision/ receives the released wheel, a launcher and the lint
# rules for `harbor lint`. The copy is never edited there; installing again replaces it.
#
#   install.sh <dataset root>
set -eu
here=$(cd "$(dirname "$0")" && pwd)
root=${1:?usage: install.sh <dataset root>}
[ -d "$root" ] || { echo "no folder $root" >&2; exit 2; }
version=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$here/src/vision/_version.py")
wheel="$here/dist/vision-$version-py3-none-any.whl"
[ -f "$wheel" ] || { echo "$wheel is missing: run tools/build.sh first" >&2; exit 1; }
target="$root/internal/vision"
rm -rf "$target"
mkdir -p "$target"
cp "$wheel" "$target/"
cat > "$target/vision" <<LAUNCHER
#!/bin/sh
# Runs the installed kit: vision init|sync|update|check <task folders>
here=\$(cd "\$(dirname "\$0")" && pwd)
exec env PYTHONPATH="\$here/vision-$version-py3-none-any.whl" python3 -m vision "\$@"
LAUNCHER
chmod +x "$target/vision"
cat > "$target/vision_rules.py" <<RULES
"""Vision's checks as rules for harbor lint; name this file under [metadata.harbor.lint] in dataset.toml."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).with_name("vision-$version-py3-none-any.whl")))

from vision.lint import *  # noqa: E402, F403
RULES
cat > "$target/README.md" <<README
# Vision

An installed copy of Vision $version (wheel SHA-256 $( (sha256sum "$wheel" 2>/dev/null || shasum -a 256 "$wheel") | cut -d' ' -f1)). It is never
edited here and is replaced by installing again.

\`\`\`bash
internal/vision/vision init tasks/<task>      # add the kit to a task that declares [metadata.vision]
internal/vision/vision sync tasks/<task>      # regenerate after changing the settings
internal/vision/vision update tasks           # move every task to this version
internal/vision/vision check tasks            # report departures from the kit's rules
\`\`\`

To run the same checks from \`harbor lint\`, add to \`dataset.toml\`:

\`\`\`toml
[metadata.harbor.lint]
rules = ["internal/vision/vision_rules.py"]
\`\`\`
README
echo "installed Vision $version in $target"
