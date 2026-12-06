FROM python:3.12-slim

# tzdata: the daily schedule, daily spending limit and "today" figures follow TZ
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv

ENV PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy TZ=Asia/Shanghai
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY config.example.yaml ./
COPY xbackup ./xbackup
COPY web ./web
RUN uv sync --frozen --no-dev

# /config: config.yaml + KEYS   /data: database, tokens, logs (SSD)
# /media: images, videos, thumbnails, avatars (HDD)   /backup: daily database copies (HDD)
ENV XB_CONFIG=/config/config.yaml XB_DATA_DIR=/data XB_MEDIA_DIR=/media XB_BACKUP_DIR=/backup \
    XB_HOST=0.0.0.0 XB_PORT=8765
VOLUME ["/config", "/data", "/media", "/backup"]
EXPOSE 8765
CMD ["/app/.venv/bin/xb", "web"]
