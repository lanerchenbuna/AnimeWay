# syntax=docker/dockerfile:1
FROM python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.6.6 /uv /usr/local/bin/uv

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    ANIMEWAY_DATA_DIR=/data \
    ANIMEWAY_SNAPSHOT_DIR=/app/knowledge_base/releases

WORKDIR /app

RUN groupadd --gid 10001 animeway \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin animeway \
    && mkdir -p /data /app/knowledge_base/releases \
    && chown -R animeway:animeway /data /app

COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project

COPY app.py ./
COPY assets ./assets
COPY components ./components
COPY core ./core
COPY data_factory ./data_factory
COPY scripts ./scripts
COPY utils ./utils
COPY knowledge_base/pilot ./knowledge_base/pilot
COPY knowledge_base/raw/README.md ./knowledge_base/raw/README.md

RUN .venv/bin/python -m data_factory.release --root /app/knowledge_base/releases --offline \
    && chown -R animeway:animeway /app /data

USER animeway

VOLUME ["/data"]
EXPOSE 8501

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD [".venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8501/_stcore/health', timeout=3).read()"]

ENTRYPOINT [
    ".venv/bin/streamlit",
    "run",
    "app.py",
    "--server.address=0.0.0.0",
    "--server.port=8501",
    "--server.headless=true",
    "--server.maxUploadSize=16",
    "--browser.gatherUsageStats=false"
]
