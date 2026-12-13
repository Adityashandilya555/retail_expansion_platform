# The ops console (#87): Operaton's webapps-neo, built from this fork's source, over every client
# engine through a same-origin proxy. For our ops team only: render.sh refuses to start without an
# IP allowlist. Build context: the repo root, e.g. from there
#   docker build -f platform/infra/ops-console/Dockerfile .
# Both base images are pinned by digest, like the engine's; bump tag and digest together.
FROM node:22-alpine@sha256:2dcba0c1231f6aeb65339ab6c76a46f4c1e5f697de5a48243abdcbf50edbc498 AS build
WORKDIR /app
COPY webapps-neo/frontend/package.json webapps-neo/frontend/package-lock.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY webapps-neo/frontend/ ./
RUN npm run build

# nginx as a user without root
FROM nginxinc/nginx-unprivileged:1.29-alpine@sha256:0c79d56aee561a1d81c63f00eee5fb5fe29279560cdc55e91425133104c7fbe6
# neo's vite.config.js builds into target/, where its Maven assembly packages it from
COPY --from=build /app/target /var/www/html/
# the image's entrypoint runs /docker-entrypoint.d/*.sh before nginx starts; ours writes the server
# block and config.json from the environment, or stops the container
COPY platform/infra/ops-console/render.sh /docker-entrypoint.d/40-zm-ops-console.sh
RUN rm /etc/nginx/conf.d/default.conf
USER 101
