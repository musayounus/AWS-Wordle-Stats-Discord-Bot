#!/usr/bin/env bash
# Proves two promises of testing/run.sh in a copy of the repository:
#   1. Files that Git doesn't track never reach the containers.
#   2. On a network that still lets tests reach this computer, they refuse to start.
set -euo pipefail
cd "$(dirname "$0")/.."
copy=$(mktemp -d)
trap 'rm -rf "$copy"' EXIT
git clone -q . "$copy/repo"
cd "$copy/repo"

before=$(bash testing/run.sh --files)
for stray in .env notes.txt credentials.json test_stray.py cogs/stray.py testing/stray.pem "utils/a b.py"; do
    echo synthetic > "$stray"
done
after=$(bash testing/run.sh --files)
[ "$before" = "$after" ] || { echo "FAILED: untracked files were packaged"; diff <(echo "$before") <(echo "$after"); exit 1; }
! grep -qE '(^|/)(\.env|README.md|docs/.*|\.github/.*)$' <<<"$after" || { echo "FAILED: more than code was packaged"; exit 1; }
echo "ok  untracked files stay out ($(wc -l <<<"$after") files packaged, 7 strays ignored)"
git clean -fdqx

sed -i 's/ -o com.docker.network.bridge.gateway_mode_ipv4=isolated//' testing/run.sh
if output=$(bash testing/run.sh -- python test_database_guard.py 2>&1) ||
        ! grep -q 'NotDisposable.*this computer (gateway' <<<"$output"; then
    echo "FAILED: an open network was not noticed"; echo "$output"; exit 1
fi
echo "ok  a network that reaches this computer is refused:"
grep -o 'this process can reach.*' <<<"$output" | tail -1
