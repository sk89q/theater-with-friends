# syntax=docker/dockerfile:1
# Debian 13 (trixie) pins the ffmpeg version we test against.
# Base images are pinned by digest; Dependabot proposes updates (see .github/dependabot.yml).
FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    PATH=/opt/venv/bin:$PATH

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# yt-dlp needs a JavaScript runtime for YouTube.
COPY --from=denoland/deno:bin@sha256:74bca2de49326b26819757c96ba4f88a1dc38e4e63e02793a34891a5f5e704b9 /deno /usr/local/bin/deno
COPY --from=ghcr.io/astral-sh/uv:0.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af /uv /usr/local/bin/uv

WORKDIR /app

# Locked dependencies.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# yt-dlp is deliberately NOT pinned: sites change and it must be refreshed often.
# It has its own layer; rebuild just this layer with
#   docker compose build --no-cache theater
RUN uv pip install --python /opt/venv/bin/python --upgrade "yt-dlp[default]"

RUN useradd --create-home --uid 1000 theater \
 && mkdir /content /work /data \
 && chown theater:theater /content /work /data
ENV THEATER_CONTENT_DIR=/content \
    THEATER_WORK_DIR=/work \
    THEATER_DATA_DIR=/data


# Used by CI: the same image plus dev dependencies and tests, so the integration
# tests run against the ffmpeg that production uses.
FROM base AS test
RUN uv sync --frozen
COPY theater ./theater
COPY tests ./tests
RUN chown -R theater:theater /app
USER theater
# Unit and integration tests; the browser test runs in CI separately.
CMD ["pytest", "-m", "not browser", "-ra"]


FROM base AS runtime
COPY theater ./theater
USER theater
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8080/api/status', timeout=3)"
CMD ["python", "-m", "theater"]
