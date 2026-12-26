# Images for the CLI, the routine API and the Evidence Console (#22).
# Build through scripts/docker.ps1 or compose.yaml, which supply the commit.
# Bases are pinned by digest: bump them deliberately for security fixes.

FROM python:3.13-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f AS python
RUN useradd --create-home --uid 10001 stock
# Market dates use the machine-local "today", so the zone is part of the image.
ENV TZ=Europe/Istanbul \
    PYTHONUTF8=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY scripts/docker_entrypoint.py ./docker_entrypoint.py
COPY stock_expert/ ./stock_expert/
ARG STOCK_EXPERT_COMMIT
RUN test -n "$STOCK_EXPERT_COMMIT" || { echo "STOCK_EXPERT_COMMIT build argument is required" >&2; exit 1; }
ENV STOCK_EXPERT_IMAGE_COMMIT=$STOCK_EXPERT_COMMIT
LABEL org.opencontainers.image.title="stock-expert" \
      org.opencontainers.image.revision=$STOCK_EXPERT_COMMIT
USER stock
ENTRYPOINT ["python", "/app/docker_entrypoint.py"]

FROM node:22-trixie-slim@sha256:45721e27b64d8e502e2f73c1662ecc4ec1e21da6c750402cbff7b508b4e42298 AS ui-build
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build
# Vite bundles its config into this folder at startup, as the non-root user.
RUN mkdir -p node_modules/.vite-temp && chown node:node node_modules/.vite-temp

FROM node:22-trixie-slim@sha256:45721e27b64d8e502e2f73c1662ecc4ec1e21da6c750402cbff7b508b4e42298 AS ui
WORKDIR /app/frontend
COPY --from=ui-build /app/frontend/package.json /app/frontend/vite.config.mjs ./
COPY --from=ui-build /app/frontend/config ./config
COPY --from=ui-build /app/frontend/node_modules ./node_modules
COPY --from=ui-build /app/frontend/dist ./dist
ARG STOCK_EXPERT_COMMIT
LABEL org.opencontainers.image.title="stock-expert-ui" \
      org.opencontainers.image.revision=$STOCK_EXPERT_COMMIT
USER node
# The only non-loopback listener. compose.yaml publishes it on 127.0.0.1 alone,
# and the API still checks the browser's own Host and Origin (#47).
CMD ["node", "node_modules/vite/bin/vite.js", "preview", "--host", "0.0.0.0"]
