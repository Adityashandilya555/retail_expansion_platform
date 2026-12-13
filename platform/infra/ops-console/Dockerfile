# The ops console (#87): Operaton's webapps-neo, built from this fork's source, over every client
# engine through a same-origin proxy. For our ops team only: render.sh refuses to start without an
# IP allowlist. Build context: the repo root (railway.json sets it), e.g.
#   docker build -f platform/infra/ops-console/Dockerfile .
FROM node:22-alpine AS build
WORKDIR /app
COPY webapps-neo/frontend/package.json webapps-neo/frontend/package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY webapps-neo/frontend/ ./
RUN npm run build

# nginx's own unprivileged build: it runs as uid 101 (nginx), never root, on a port above 1024
FROM nginxinc/nginx-unprivileged:1.29-alpine
USER root
COPY --from=build --chown=101:101 /app/dist /var/www/html/
# the official entrypoint runs /docker-entrypoint.d/*.sh before nginx starts; ours writes the
# server block and config.json from OPS_ENGINES, OPS_ALLOW and PORT, or stops the container
COPY platform/infra/ops-console/render.sh /docker-entrypoint.d/40-zm-ops-console.sh
RUN chmod +x /docker-entrypoint.d/40-zm-ops-console.sh && rm -f /etc/nginx/conf.d/default.conf \
  && chown 101:101 /etc/nginx/conf.d
USER 101
