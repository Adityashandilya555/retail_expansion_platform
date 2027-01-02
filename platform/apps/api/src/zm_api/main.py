from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.routing import Route

from zm_api import (
    activity,
    approval_requests,
    archives,
    attention,
    auth,
    brand,
    bulk,
    cases_routes,
    change_requests,
    checks,
    client_log,
    client_mcp,
    client_setup,
    client_tokens,
    clients,
    connections,
    copies,
    cr_assistant,
    cr_review,
    decisions,
    drafts,
    dropped,
    endings,
    errors,
    escalate,
    files,
    flow_requests,
    holidays,
    hooks,
    imports,
    junk,
    kpis_routes,
    limits_routes,
    lists,
    logs,
    lookups,
    mcp_endpoint,
    mcp_oauth,
    migration,
    missing_details,
    more_time_routes,
    notifications_routes,
    org_moves,
    outbox,
    overwritten,
    owner_team,
    owner_tokens,
    people,
    preview,
    publish,
    rehearsal,
    rehearsal_log,
    release_change,
    search,
    second_step,
    sentry,
    settings,
    signup_page,
    tasks_routes,
    trials,
    ui,
    uniques,
)
from zm_api.agent import loop
from zm_api.context import PREVIEW_HEADERS, PlatformRegistry, Resolver


def create_app(resolver: Resolver | None = None) -> FastAPI:
    """`resolver` defaults to the registry in PLATFORM_DATABASE_URL; tests pass fake rows."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        settings.mcp_oauth_issuer()  # a bad MCP_OAUTH_ISSUER stops the start, not a later /mcp call
        async with mcp.run(), client_side_mcp.run():
            yield
        await app.state.resolver.aclose()
        await app.state.platform.aclose()

    app = FastAPI(title="Z-Matrix Platform API", lifespan=lifespan, responses=errors.RESPONSES)
    app.state.platform = PlatformRegistry()  # client registry + owner tables
    app.state.resolver = resolver or Resolver(app.state.platform)
    app.state.workspace_limit = auth.RateLimit(10, 60.0)  # POST /auth/workspace: 10/min/IP
    # sign-ins and accepted invites (issue 673), per address; sign-ins per account
    app.state.sign_in_address_limit = auth.RateLimit(*auth.SIGN_IN_ADDRESS)
    app.state.sign_in_limit = auth.RateLimit(*auth.SIGN_IN_ACCOUNT)
    app.state.forgot_limit = auth.RateLimit(3, 3600.0)  # password mails per owner (issue 727)
    app.state.code_limit = auth.RateLimit(10, 900.0)  # codes per owner, wherever asked for
    app.state.limit_told = auth.RateLimit(1, auth.SIGN_IN_ACCOUNT[1])  # "sign-ins used up" mails
    app.state.session_limit = auth.RateLimit(*auth.SESSIONS)  # refresh and sign-out, per address
    app.state.hook_ip_limit = auth.RateLimit(*hooks.RATE_IP)  # before the client is looked up
    # POST /app/admin/change-requests/draft: 20 Claude calls an hour per client admin
    app.state.draft_limit = auth.RateLimit(20, 3600.0)
    # /app/admin/workflow/ask: one message can take a dozen calls
    app.state.flow_limit = auth.RateLimit(90, 3600.0)
    # POST /app/unique-check: a form asks as each unique field is left; no probing for values
    app.state.unique_limit = auth.RateLimit(60, 60.0)
    app.state.hook_limit = auth.RateLimit(*hooks.RATE)  # POST /hooks/{client}/…, per client and IP
    app.state.oauth = mcp_oauth.SqlStore(app.state.platform)  # MCP sign-in (S3-06)
    app.state.oauth_limit = mcp_oauth.limit()
    errors.install(app)
    for router in (
        auth.router,
        auth.app_routes,
        auth.owner_auth,
        auth.owner_routes,
        clients.routes,
        client_setup.routes,
        drafts.routes,
        brand.routes,
        brand.public,
        publish.routes,
        decisions.routes,
        checks.routes,
        overwritten.routes,
        uniques.routes,
        uniques.app_routes,
        org_moves.routes,
        migration.routes,
        endings.routes,
        dropped.routes,
        release_change.owner_routes,
        release_change.routes,
        rehearsal_log.routes,
        preview.routes,
        tasks_routes.routes,
        notifications_routes.routes,
        more_time_routes.routes,
        cases_routes.routes,
        archives.routes,
        junk.routes,
        escalate.routes,
        bulk.routes,
        bulk.owner_routes,
        attention.routes,
        attention.owner_routes,
        files.routes,
        hooks.hook_routes,
        hooks.owner_routes,
        connections.owner_routes,
        ui.routes,
        kpis_routes.routes,
        activity.routes,
        search.routes,
        signup_page.public,
        signup_page.routes,
        people.routes,
        lists.routes,
        holidays.routes,
        limits_routes.routes,
        missing_details.routes,
        approval_requests.routes,
        imports.routes,
        lookups.routes,
        people.people_routes,
        people.owner_routes,
        rehearsal.routes,
        outbox.owner_routes,
        owner_tokens.routes,
        owner_team.routes,
        client_log.routes,
        copies.routes,
        trials.routes,
        owner_team.public,
        second_step.routes,
        second_step.public,
        mcp_oauth.public,
        mcp_oauth.routes,
        change_requests.routes,
        cr_assistant.routes,
        cr_review.routes,
        flow_requests.routes,
        client_tokens.routes,
        loop.routes,
    ):
        app.include_router(router)
    # a Route, not a Mount: a Mount answers `/mcp` with a redirect to `/mcp/`. POST only: stateless
    # JSON needs no GET stream or DELETE of a session, so their SDK paths stay closed (405)
    mcp = mcp_endpoint.Endpoint()
    app.router.routes.append(Route(mcp_endpoint.PATH, mcp, methods=["POST"]))
    client_side_mcp = client_mcp.ClientEndpoint()
    app.router.routes.append(Route(client_mcp.PATH, client_side_mcp, methods=["POST"]))
    # Outermost last: CORS → RequestLog → CrashGuard → routes. CORS headers reach every response,
    # a crash's 500 too, so the browser can read it. CORS answers preflights itself, so those
    # aren't logged; every request that reaches the app gets one log line and an X-Request-Id.
    app.add_middleware(errors.CrashGuard)
    app.add_middleware(logs.RequestLogMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allowed_origins(),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Idempotency-Key",
            "X-Request-Id",
            second_step.HEADER,
            *PREVIEW_HEADERS,
        ],
        expose_headers=["X-Request-Id", "X-Truncated"],
    )

    @app.get("/healthz")
    async def healthz() -> dict[str, bool]:
        return {"ok": True}

    return app


logs.configure(settings.log_level())
sentry.init()
app = create_app()
