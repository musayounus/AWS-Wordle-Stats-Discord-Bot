# The test runner. testing/run.sh feeds it files known to Git and nothing else, so no
# .env, key or log on the computer can end up inside.
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
# The programs that ops/upgrade.sh, db/backup.py and db/recovery.py run.
RUN apt-get -qq update && apt-get -qq install -y --no-install-recommends postgresql-client-17 git >/dev/null 2>&1
WORKDIR /app
COPY requirements.txt .
# The same files stay in /wheels, for an upgrade test that installs a release without internet.
RUN --mount=type=cache,target=/root/.cache/pip pip download --quiet --require-hashes -d /wheels -r requirements.txt \
 && pip install --quiet --root-user-action=ignore --require-hashes --no-index --find-links /wheels -r requirements.txt
COPY . .
ENV PYTHONPATH=/app:/app/testing/site PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
