# Build context: platform/ (docker compose sets it; by hand: docker build -f apps/api/Dockerfile .)
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never PYTHONUNBUFFERED=1
WORKDIR /app
# The whole uv workspace is copied because --frozen checks every member against uv.lock.
COPY pyproject.toml uv.lock ./
COPY apps/api apps/api
COPY apps/worker apps/worker
COPY packages/compiler packages/compiler
COPY packages/schema packages/schema
# starter templates: `zm-api templates sync` and `zm-api drafts seed` read them (#18, #23)
COPY packages/templates packages/templates
# the UI packages' catalogue: validation checks pages against it, the agent lists it (#37)
COPY packages/zm-blocks/catalogue.json packages/zm-blocks/pages.json packages/zm-blocks/
# The pre-deploy (`zm-worker vault-migrate --ready`, .railway/railway.ts) brings every ready
# client's vault to these migrations before this version takes traffic.
COPY infra/supabase/client infra/supabase/client
# Wheels only (--no-build): no setup/build-backend code runs. Our own code is not installed;
# it runs from source via PYTHONPATH. zm-worker's dependencies are zm-api's plus psycopg, which
# that pre-deploy uses.
RUN uv sync --frozen --no-dev --no-build --no-install-workspace --package zm-worker
RUN useradd --system --no-create-home zm
USER zm
# The API imports the workspace packages it publishes with (#23): compiler and schema; the
# pre-deploy runs zm_worker.
ENV PATH="/app/.venv/bin:$PATH" PYTHONPATH="/app/apps/api/src:/app/apps/worker/src:/app/packages/compiler/src:/app/packages/schema/src"
EXPOSE 8000
# Railway injects $PORT; compose and local runs use 8000.
# --no-access-log: zm_api.logs writes the one JSON line per request (#21).
# --forwarded-allow-ips: trust Railway's X-Forwarded-* (only its edge reaches this port), for the
# scheme and the logs. The limits per visitor read X-Real-IP on Railway: zm_api.visitor.
CMD ["sh", "-c", "exec uvicorn zm_api.main:app --host 0.0.0.0 --port ${PORT:-8000} --no-access-log --forwarded-allow-ips '*'"]
