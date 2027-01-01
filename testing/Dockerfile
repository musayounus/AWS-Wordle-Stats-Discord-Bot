# The test runner. testing/run.sh feeds it files known to Git and nothing else, so no
# .env, key or log on the computer can end up inside.
FROM python:3.12-slim
# pg_dump and pg_restore 17, to exercise the restore step of ops/upgrade.sh.
RUN apt-get -qq update && apt-get -qq install -y --no-install-recommends postgresql-client-17 >/dev/null 2>&1
WORKDIR /app
COPY requirements.txt .
RUN pip install --quiet --no-cache-dir --root-user-action=ignore -r requirements.txt
COPY . .
ENV PYTHONPATH=/app:/app/testing/site PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
