#!/usr/bin/env bash
# Installs requirements.txt twice, from the internet, in two new containers that share
# nothing. Both must end up with exactly the packages and versions that are written there.
# A third time with other hashes, which has to be refused.
set -euo pipefail
export MSYS_NO_PATHCONV=1
cd "$(dirname "$0")/.."
PYTHON=$(sed -n 's/^FROM //p' testing/Dockerfile)
OUT=$(mktemp -d)
trap 'rm -rf "$OUT"' EXIT

install() {     # NAME, with the requirements on standard input
    docker run --rm -i "$PYTHON" sh -c '
        cat > r.txt && python -m venv /new &&
        /new/bin/pip install -q --no-cache-dir --disable-pip-version-check --require-hashes -r r.txt >&2 &&
        /new/bin/pip check >&2 && /new/bin/pip freeze' > "$OUT/$1" 2> "$OUT/$1.err"
}

expected() {    # what is written there, for this Python and system
    docker run --rm -i "$PYTHON" python -c '
import sys
from pip._vendor.packaging.requirements import Requirement
for line in sys.stdin:
    if line.strip() and line[0] not in " #":
        r = Requirement(line.rstrip(" \\\n"))
        if not r.marker or r.marker.evaluate():
            print(f"{r.name}{r.specifier}")' > "$OUT/expected"
}

zeros=$(printf '0%.0s' {1..64})
install first < requirements.txt & first=$!
install second < requirements.txt & second=$!
sed -E "s/sha256:[0-9a-f]{64}/sha256:$zeros/" requirements.txt | install changed & changed=$!
expected < requirements.txt
wait $first || { cat "$OUT/first.err"; exit 1; }
wait $second || { cat "$OUT/second.err"; exit 1; }
if wait $changed || ! grep -q "DO NOT MATCH THE HASHES" "$OUT/changed.err"; then
    echo "FAIL other files than the recorded ones were installed"; exit 1
fi
plain() { tr 'A-Z_.' 'a-z--' < "$OUT/$1" | sort; }
diff <(plain first) <(plain expected)
diff <(plain second) <(plain expected)
echo "ok  two clean installs are equal, and exactly what requirements.txt says ($(wc -l < "$OUT/expected") packages)"
echo "ok  files with other hashes are refused"
echo "    $PYTHON"
