#!/usr/bin/env bash
# Runs the tests in new containers that can reach nothing else, then removes them.
#
#   testing/run.sh              every mandatory check
#   testing/run.sh -- CMD...    CMD in the same environment, e.g. python known_defects.py
#   testing/run.sh --files      only list the files the containers would get
#
# What keeps a test away from anything real:
#   - A new PostgreSQL 17 per part, in memory, with no published port.
#   - A Docker network of its own. --internal removes the route to the internet, but on its
#     own still leaves this computer reachable at the gateway address, so the gateway is
#     removed too (gateway mode "isolated"). Docker without that mode can't run the tests.
#   - Only files Git tracks, and of those only the code. A new file has to be staged first.
# testing/database.py checks the network and the server again from the inside, before it
# creates or drops anything, and testing/site refuses connections to any other address.
set -euo pipefail
export MSYS_NO_PATHCONV=1
cd "$(dirname "$0")/.."

PARALLEL=${PARALLEL:-4}
# Exactly the image that was tested. Python's is in testing/Dockerfile.
POSTGRES=postgres:17@sha256:00bac32e99d4924150fa2a55aa5ae7ef0cea493b04f9484af55219ca20152a57
RUN=crownle-test-$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')
LOGS=$(mktemp -d)

# The tracked files as they are in the working copy, without touching the real index.
CODE=(bot.py config.py requirements.in requirements.txt aws cogs db ops testing utils known_defects.py ':(glob)test_*.py')
index=$(git rev-parse --absolute-git-dir)/$RUN.index
# With its time: that is how Git notices a file changed in the same second, to the same length.
cp -p "$(git rev-parse --git-path index)" "$index"
TREE=$(GIT_INDEX_FILE=$index git -c core.safecrlf=false add -u && GIT_INDEX_FILE=$index git write-tree)
rm -f "$index"
if [ "${1:-}" = "--files" ]; then
    git archive "$TREE" -- "${CODE[@]}" | tar -t | grep -v '/$'
    rm -rf "$LOGS"
    exit
fi
left_out=$(git ls-files -o --exclude-standard -- "${CODE[@]}")
[ -z "$left_out" ] || echo "not included, because Git doesn't track them:" $left_out

cleanup() {
    for kind in container network; do
        ids=$(docker $kind ls -q $([ $kind = container ] && echo -a) --filter "label=run=$RUN")
        [ -z "$ids" ] || docker $kind rm $([ $kind = container ] && echo -fv) $ids >/dev/null
    done
    docker image rm "$RUN" >/dev/null 2>&1 || true
    rm -rf "$LOGS"
}
trap cleanup EXIT

git archive "$TREE" -- "${CODE[@]}" | docker build -q -t "$RUN" -f testing/Dockerfile - >/dev/null
echo "code: tree $TREE ($(git rev-parse --short HEAD)$(git diff --quiet HEAD -- || echo ' plus uncommitted changes'))"

# isolated NAME CMD...   one command with a database and a network of its own
isolated() {
    local name=$RUN-$1 token server; shift
    token=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
    docker network create --internal -o com.docker.network.bridge.gateway_mode_ipv4=isolated \
        --label "run=$RUN" "$name" >/dev/null || return 1
    docker run -d --name "$name-db" --label "run=$RUN" --network "$name" --network-alias db \
        --tmpfs /var/lib/postgresql/data --tmpfs /small:size=24m,uid=999,gid=999,mode=700 \
        -e POSTGRES_PASSWORD=synthetic \
        "$POSTGRES" -c "crownle.test_run=$token" -c fsync=off >/dev/null || return 1
    for _ in $(seq 120); do
        docker exec "$name-db" pg_isready -q -h 127.0.0.1 -U postgres && break
        sleep 0.25
    done
    # Asked inside the container itself, so the tests can tell it from any other server.
    server=$(docker exec "$name-db" psql -h 127.0.0.1 -U postgres -Atc \
        'SELECT system_identifier FROM pg_control_system()') || return 1
    # What makes this a server for rehearsals. See `rehearsing` in db/recovery.py.
    docker exec "$name-db" psql -h 127.0.0.1 -U postgres -qAt -c "ALTER SYSTEM SET crownle.rehearsal = '$server'" \
        -c 'SELECT pg_reload_conf()' >/dev/null || return 1
    echo "network: $(docker network inspect -f \
        'internal={{.Internal}}, gateway mode {{index .Options "com.docker.network.bridge.gateway_mode_ipv4"}}' \
        "$name"), published ports: $(docker port "$name-db" | wc -l), server $server"
    # /small, here and above, is for filling up: a disk that really is full.
    docker run --rm --label "run=$RUN" --network "$name" --tmpfs /small:size=1m \
        -e TEST_ADMIN_DSN=postgres://postgres:synthetic@db:5432/postgres \
        -e "CROWNLE_TEST_RUN=$token" -e "CROWNLE_TEST_SERVER=$server" -e "CROWNLE_TEST_NOW=${NOW:-}" \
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
# A part that died before its summary has no RESULT line, and is a failure above.
awk '/^RESULT /{for (i = 3; i < NF; i += 2) sum[$i] += $(i + 1); parts++}
     END {printf "TOTAL  parts %d", parts
          split("files mandatory passed failed skipped not-run unlisted", names, " ")
          for (i = 1; i in names; i++) printf "  %s %d", names[i], sum[names[i]]; print ""}' "$LOGS"/*.log
# That a group is missing from testing/parts.sh shows only from outside.
cat "$LOGS"/*.log | docker run --rm -i --network none "$RUN" python -m testing.suite --covered || status=1
exit $status
