# The test suite, as CI runs it: the service's locked requirements, as the service image installs them, with
# src/ and tests/. The tests mock every database and HTTP call, so nothing else runs here.
# Built from a context the Jenkinsfile pipes in (tar of requirements.lock.txt, src, tests and this file),
# because the repository's .dockerignore keeps tests/ out of the service image.
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=60 \
    PIP_RETRIES=10

WORKDIR /app
COPY requirements.lock.txt ./
RUN pip install --no-cache-dir -r requirements.lock.txt
COPY src ./src
COPY tests ./tests
ENV PYTHONPATH=/app/src

RUN useradd --create-home tester && chown -R tester /app
USER tester

CMD ["python", "-m", "unittest", "discover", "-s", "tests", "-t", "."]
