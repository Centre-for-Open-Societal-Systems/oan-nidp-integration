FROM python:3.12-slim-bookworm

# The build only downloads Python packages from PyPI, at the exact versions in
# requirements.lock.txt. No apt-get, git or GitHub (the old apt-get step used to
# hang for hours on slow networks).
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=60 \
    PIP_RETRIES=10 \
    COMMON_WORKER_TYPE=local

WORKDIR /app

# 1) Third-party dependencies, exact versions. This layer is only rebuilt when
#    requirements.lock.txt changes. The cache mount keeps downloaded packages on
#    the build machine between builds, so even then little is re-downloaded.
COPY requirements.lock.txt ./
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r requirements.lock.txt

# 2) This service itself is not pip-installed: it runs via `python -m` and has
# no entry points, so putting src/ on PYTHONPATH is enough. A code change
# only re-runs this COPY (seconds).
COPY src ./src
ENV PYTHONPATH=/app/src

RUN adduser --disabled-password --gecos "" appuser \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8001

CMD ["python", "-m", "openg2p_farmer_profile_dedup.main", "run"]
