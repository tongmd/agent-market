FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    AGENT_MARKET_DB=/data/market.db

WORKDIR /app
RUN groupadd --gid 10001 market \
    && useradd --uid 10001 --gid market --no-create-home --shell /usr/sbin/nologin market \
    && mkdir -p /data \
    && chown market:market /data

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
COPY skills ./skills
RUN pip install --no-cache-dir uv==0.11.3 \
    && uv sync --frozen --no-dev --no-editable

ENV PATH="/app/.venv/bin:$PATH"
USER market
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).close()"
CMD ["agent-market", "serve", "--host", "0.0.0.0", "--port", "8000"]
