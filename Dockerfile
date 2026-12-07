# Streamline web UI and CLI in one image.
#
#   docker compose up -d                                   # web UI on :5051; set up from Settings
#   docker compose run --rm streamline ./recommend setup   # or set up from the terminal
#
# All app data lives in the single STREAMLINE_HOME folder (/config), mounted
# from the host (see compose.yaml); the image itself keeps nothing.
FROM python:3.12-slim

# Shown in the page footer and /healthz; the release workflow passes the tag or commit.
ARG STREAMLINE_VERSION=dev
ENV STREAMLINE_VERSION=$STREAMLINE_VERSION \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    STREAMLINE_HOST=0.0.0.0 \
    STREAMLINE_PORT=5051 \
    STREAMLINE_HOME=/config \
    HOME=/tmp \
    RCLONE_CONFIG=/config/data/rclone.conf

# sqlite3 is for inspecting or fixing data/streamline.db by hand; rclone uploads
# backups to cloud storage, with its settings kept in the app data folder (RCLONE_CONFIG).
RUN apt-get update \
    && apt-get install -y --no-install-recommends sqlite3 rclone ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
# compose.yaml may run the container as another user ID (PUID/PGID); the app only writes to /config.
RUN useradd --uid 1000 --create-home streamline \
    && mkdir -p /config \
    && chown streamline:streamline /config
USER streamline

EXPOSE 5051
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s \
    CMD python -c "import urllib.request, sys; urllib.request.urlopen('http://127.0.0.1:5051/healthz', timeout=4)" || exit 1

# One worker: background jobs and their status live in the web process.
# Load config first: an unusable app folder then stops the container with its
# message, instead of gunicorn restarting the failing worker forever.
CMD ["sh", "-c", "python -c 'import config' && exec gunicorn --workers 1 --bind 0.0.0.0:5051 --timeout 120 recommender.web:app"]
