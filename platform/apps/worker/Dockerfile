# Build context: platform/ (docker compose sets it; by hand: docker build -f apps/worker/Dockerfile .)
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never PYTHONUNBUFFERED=1
WORKDIR /app
# The whole uv workspace is copied because --frozen checks every member against uv.lock.
COPY pyproject.toml uv.lock ./
COPY apps/api apps/api
COPY apps/worker apps/worker
COPY packages/compiler packages/compiler
COPY packages/schema packages/schema
COPY infra/supabase/client infra/supabase/client
# Wheels only (--no-build): no setup/build-backend code runs. Our own code is not installed;
# it runs from source via PYTHONPATH.
RUN uv sync --frozen --no-dev --no-build --no-install-workspace --package zm-worker
# pg_dump for the nightly copies (issue 701): of the databases' own major version (17, as Supabase's
# and docker-compose's), from PostgreSQL's repository, whose key comes with Debian's package
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-common ca-certificates \
    && /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y \
    && apt-get install -y --no-install-recommends postgresql-client-17 \
    && rm -rf /var/lib/apt/lists/*
RUN useradd --system --no-create-home zm
USER zm
ENV PATH="/app/.venv/bin:$PATH" PYTHONPATH="/app/apps/worker/src:/app/apps/api/src:/app/packages/compiler/src:/app/packages/schema/src"

CMD ["python", "-m", "zm_worker"]
