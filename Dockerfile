FROM node:24.22.3-bookworm-slim@sha256:873f586f3794f52281bd039bf02c048a0be08fde619338f9941bad1eb6b34530 AS frontend
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run test && npm run lint && npm run build

FROM python:3.14.10-slim-bookworm@sha256:e60ad028afdcdd14772a3d46decf0eaf616720f9102aeb4397a2045ff6718c3d AS python-deps
WORKDIR /app/backend
COPY backend/requirements.txt ./
RUN python -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir --require-hashes -r requirements.txt

FROM python:3.14.10-slim-bookworm@sha256:e60ad028afdcdd14772a3d46decf0eaf616720f9102aeb4397a2045ff6718c3d AS python-base
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH=/app/backend/src \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app/backend
COPY --from=python-deps /opt/venv /opt/venv
EXPOSE 8000
HEALTHCHECK --interval=5s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/ready', timeout=4)"]
CMD ["uvicorn", "personal_learning_app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers", "--no-access-log"]

FROM python-base AS test-deps
COPY backend/requirements-dev.txt ./
RUN pip install --no-cache-dir --require-hashes -r requirements-dev.txt
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && python -m playwright install --with-deps --only-shell chromium \
    && rm -rf /var/lib/apt/lists/*

FROM python-base AS runtime
COPY backend/src/ ./src/
COPY backend/migrations/ ./migrations/
COPY backend/alembic.ini ./
COPY --from=frontend /app/frontend/dist /app/frontend/dist
USER 1000:1000

FROM test-deps AS test
# 운영과 동일한 앱·migration·프론트엔드 결과를 테스트 도구 위에 복사합니다.
COPY --from=runtime /app/ /app/
COPY backend/pyproject.toml ./
COPY backend/tests/ ./tests/
COPY docs/examples/knowledge-sync/ /app/docs/examples/knowledge-sync/
COPY scripts/ /app/scripts/
ENV PYTEST_ADDOPTS="-p no:cacheprovider" RUFF_CACHE_DIR=/tmp/ruff-cache
USER 1000:1000
