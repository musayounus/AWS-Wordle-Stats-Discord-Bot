#!/usr/bin/env bash
# The real ops/upgrade.sh and service files, with real systemd, sudo and a local PostgreSQL 17,
# the way ops/RUNBOOK.md installs them. test_upgrade.py has every failure, with stand-ins for
# these. This shows that the stand-ins tell the truth.
#
# Two containers without any network, side by side. systemd needs --privileged to run in one. That
# gives root in the container every capability and every device of the computer, without seccomp or
# AppArmor: it could do anything to the computer that Docker runs on. Nothing in here tries to, the
# containers get no folder, secret or network, and only files that Git tracks. But they don't
# protect anything either. So this runs only where the computer itself is thrown away afterwards:
# on GitHub's own runners, and not on a developer's computer, a server or a self-hosted runner.
set -euo pipefail
if [ "${GITHUB_ACTIONS:-}/${RUNNER_ENVIRONMENT:-}" != true/github-hosted ]; then
    echo "Refusing to start privileged containers here: only on a runner that GitHub throws away afterwards."
    exit 2
fi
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
