#!/usr/bin/env bash
# Runs the tests in new containers that can reach nothing else, then removes them.
#
#   testing/run.sh              every mandatory check, then the known defects
#   testing/run.sh -- CMD...    CMD in the same environment, e.g. python test_migrations.py
#
# Isolation is structural. Each run gets its own Docker network with no route out and no
# published port, and its own PostgreSQL 17 that lives in memory. The code comes from a Git
# tree, so ignored files such as .env never leave the computer. testing/database.py checks
# all of this again from the inside before it drops or creates anything.
set -euo pipefail
export MSYS_NO_PATHCONV=1
cd "$(dirname "$0")/.."

PARALLEL=${PARALLEL:-4}
RUN=crownle-test-$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')
LOGS=$(mktemp -d)

# What a commit of the working copy would hold, without touching the real index.
index=$(git rev-parse --absolute-git-dir)/$RUN.index
TREE=$(GIT_INDEX_FILE=$index git -c core.safecrlf=false add -A && GIT_INDEX_FILE=$index git write-tree)
rm -f "$index"

cleanup() {
    for kind in container network; do
        ids=$(docker $kind ls -q $([ $kind = container ] && echo -a) --filter "label=run=$RUN")
        [ -z "$ids" ] || docker $kind rm $([ $kind = container ] && echo -fv) $ids >/dev/null
    done
    docker image rm "$RUN" >/dev/null 2>&1 || true
    rm -rf "$LOGS"
}
trap cleanup EXIT

git archive "$TREE" | docker build -q -t "$RUN" -f testing/Dockerfile - >/dev/null
echo "code: tree $TREE ($(git rev-parse --short HEAD)$(git diff --quiet HEAD -- && [ -z "$(git ls-files -o --exclude-standard)" ] || echo ' plus uncommitted changes'))"

# isolated NAME CMD...   one command with a database and a network of its own
isolated() {
    local name=$RUN-$1 token; shift
    token=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
    docker network create --internal --label "run=$RUN" "$name" >/dev/null
    docker run -d --name "$name-db" --label "run=$RUN" --network "$name" --network-alias db \
        --tmpfs /var/lib/postgresql/data -e POSTGRES_PASSWORD=synthetic \
        postgres:17 -c "crownle.test_run=$token" -c fsync=off >/dev/null
    for _ in $(seq 120); do
        docker exec "$name-db" pg_isready -q -h 127.0.0.1 -U postgres && break
        sleep 0.25
    done
    echo "network: internal=$(docker network inspect -f '{{.Internal}}' "$name"), published ports: $(docker port "$name-db" | wc -l)"
    docker run --rm --label "run=$RUN" --network "$name" \
        -e TEST_ADMIN_DSN=postgres://postgres:synthetic@db:5432/postgres \
        -e "CROWNLE_TEST_RUN=$token" -e "CROWNLE_TEST_NOW=${NOW:-}" \
        "$RUN" "$@"
}

if [ "${1:-}" = "--" ]; then
    shift
    isolated once "$@"
    exit
fi

# part NAME CMD...   the same, in the background, with its output kept in one piece
part() {
    while [ "$(jobs -rp | wc -l)" -ge "$PARALLEL" ]; do wait -n || true; done
    { isolated "$@" > "$LOGS/$1.log" 2>&1 && echo 0 || echo 1; } > "$LOGS/$1.exit" &
}

source testing/parts.sh
wait

status=0
for log in "$LOGS"/*.log; do
    name=$(basename "$log" .log)
    [ -z "${GITHUB_ACTIONS:-}" ] || echo "::group::$name"
    echo "=== $name"
    cat "$log"
    [ -z "${GITHUB_ACTIONS:-}" ] || echo "::endgroup::"
    [ "$(cat "$LOGS/$name.exit")" = 0 ] || { status=1; echo "FAILED: $name"; }
done
echo
echo "=== totals"
grep -h '^RESULT ' "$LOGS"/*.log | sort
exit $status
