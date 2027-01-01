# The test runner. testing/run.sh feeds it files known to Git and nothing else, so no
# .env, key or log on the computer can end up inside.
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --quiet --no-cache-dir --root-user-action=ignore -r requirements.txt
COPY . .
ENV PYTHONPATH=. PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
