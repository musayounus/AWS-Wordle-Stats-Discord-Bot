#!/usr/bin/env bash
# The real ops/upgrade.sh and service files, with real systemd, sudo and a local PostgreSQL 17,
# the way ops/RUNBOOK.md installs them. test_upgrade.py has every failure, with stand-ins for
# these. This shows that the stand-ins tell the truth.
#
# Two containers without any network, side by side. systemd needs --privileged to run in one.
set -euo pipefail
export MSYS_NO_PATHCONV=1
cd "$(dirname "$0")/.."
RUN=crownle-systemd-$(od -An -N6 -tx1 /dev/urandom | tr -d ' \n')
trap 'docker rm -fv "$RUN-going-live" "$RUN-going-back" >/dev/null 2>&1 || true; docker image rm "$RUN" "$RUN-base" >/dev/null 2>&1 || true' EXIT

# The same files and packages as for the other tests.
files=$(testing/run.sh --files | grep -v '^not included')
tar -c $files | docker build -q -t "$RUN-base" -f testing/Dockerfile - >/dev/null
docker build -q -t "$RUN" - >/dev/null <<DOCKER
FROM $RUN-base
RUN apt-get -qq update && apt-get -qq install -y --no-install-recommends systemd dbus sudo postgresql-17 >/dev/null 2>&1
CMD ["/lib/systemd/systemd"]
DOCKER

scenario() {
    docker run -d --name "$RUN-$1" --privileged --cgroupns=private --network none --tmpfs /run --tmpfs /run/lock "$RUN" >/dev/null
    for _ in $(seq 30); do docker exec "$RUN-$1" sudo -u postgres psql -qAtc 'SELECT 1' >/dev/null 2>&1 && break; sleep 1; done
    docker exec "$RUN-$1" bash testing/systemd/inside.sh "$1"
}
scenario going-live & one=$!
scenario going-back & two=$!
status=0
wait $one || status=1
wait $two || status=1
exit $status
