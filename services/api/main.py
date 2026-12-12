"""
Krova API.

One FastAPI app serving the dashboard, onboarding and channel webhooks.
The workers and the voice service are separate processes that share this
codebase's models - not separate systems with their own idea of a tenant.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from services.api import voice_proxy
from services.api.widget_cors import WidgetCORSMiddleware
from services.api.audit_middleware import ActivityLogMiddleware
from services.api.routers import (
    account,
    analytics,
    approvals,
    auth,
    call_campaigns,
    feedback_campaigns,
    contact_files,
    call_scripts,
    campaigns,
    capabilities,
    canned_responses,
    commands,
    owner,
    push,
    cases,
    channels,
    conversations,
    crm,
    knowledge,
    dashboard,
    escalations,
    indiamart,
    justdial,
    email_leads,
    leads,
    leads_import,
    lead_forms,
    lead_sources,
    receivables,
    zoho,
    export,
    flow_exchange,
    flows,
    gmail_channel,
    insurance_claims,
    integrations,
    kiosk,
    ledger,
    migration,
    messages,
    onboarding,
    orders,
    payments,
    products,
    quotations,
    properties,
    public_api,
    queue,
    post_call_rules,
    help as help_router,
    scheduling,
    signals,
    team,
    routing_rules,
    billing,
    team_activity,
    templates,
    trust,
    team_calls,
    admin,
    voice_provisioning,
    webhooks,
    web_chat,
    ai_actions,
    team_requests,
    feedback,
    widget,
    widget_asset,
)
from shared.config.settings import settings
from shared.db.session import check_db_connection, get_engine
from shared.utils import log_redaction
from shared.utils.logging import get_logger

log_redaction.install()
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    logger.info(
        "Krova API starting (version=%s environment=%s)",
        settings.app_version,
        settings.environment,
    )

    if not await check_db_connection():
        # Refuse to start rather than serve 500s. A container that exits is
        # visible; one that accepts traffic and fails every request is not.
        raise RuntimeError("Cannot start: database is unreachable")

    # Scheduled work. Token refresh is the one that matters most: without it
    # every client goes silent 60 days after they onboard, each on a different
    # day, with no error anywhere.
    from services.api.scheduler import build as build_scheduler

    scheduler = build_scheduler()
    scheduler.start()
    logger.info(
        "scheduler started - token refresh 03:30 IST, analysis 22:00 IST, "
        "stalled-job reclaim every 5m"
    )

    logger.info("Krova API ready")
    yield

    scheduler.shutdown(wait=False)

    await get_engine().dispose()
    logger.info("Krova API stopped")


app = FastAPI(
    title="Krova API",
    version=settings.app_version,
    lifespan=lifespan,
    # The schema describes every endpoint we have. That is a map for us in
    # development and a map for everyone else in production.
    docs_url="/docs" if settings.is_development else None,
    redoc_url=None,
    openapi_url="/openapi.json" if settings.is_development else None,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Added after the blanket CORSMiddleware above so it wraps outside it
# (Starlette applies middleware outside-in in reverse add order) and
# handles /api/v1/widget/* preflight/CORS itself, before the blanket
# middleware's own static origin list ever sees a widget request - see
# widget_cors.py's own docstring for why this can't just be one more
# origin in that static list.
app.add_middleware(WidgetCORSMiddleware)
app.add_middleware(ActivityLogMiddleware)


@app.exception_handler(Exception)
async def unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
    """
    Last resort. Log everything, tell the caller nothing.

    Stack traces and driver errors in a response body describe our schema to
    whoever is probing it.
    """
    logger.exception("unhandled error on %s %s", request.method, log_redaction.mask_path(request.url.path))
    return JSONResponse(
        status_code=500, content={"detail": "Something went wrong on our side"}
    )


API_PREFIX = "/api/v1"
app.include_router(auth.router, prefix=API_PREFIX)
app.include_router(admin.router, prefix=API_PREFIX)
app.include_router(billing.router, prefix=API_PREFIX)
app.include_router(channels.router, prefix=API_PREFIX)
app.include_router(ledger.router, prefix=API_PREFIX)
app.include_router(payments.router, prefix=API_PREFIX)
app.include_router(templates.router, prefix=API_PREFIX)
app.include_router(account.router, prefix=API_PREFIX)
app.include_router(messages.router, prefix=API_PREFIX)
app.include_router(conversations.router, prefix=API_PREFIX)
app.include_router(crm.router, prefix=API_PREFIX)
app.include_router(approvals.router, prefix=API_PREFIX)
app.include_router(knowledge.router, prefix=API_PREFIX)
app.include_router(campaigns.router, prefix=API_PREFIX)
app.include_router(call_campaigns.router, prefix=API_PREFIX)
app.include_router(feedback_campaigns.router, prefix=API_PREFIX)
app.include_router(contact_files.router, prefix=API_PREFIX)
app.include_router(call_scripts.router, prefix=API_PREFIX)
app.include_router(analytics.router, prefix=API_PREFIX)
app.include_router(migration.router, prefix=API_PREFIX)
app.include_router(voice_provisioning.router, prefix=API_PREFIX)
app.include_router(team_calls.router, prefix=API_PREFIX)
app.include_router(post_call_rules.router, prefix=API_PREFIX)
app.include_router(help_router.router, prefix=API_PREFIX)
app.include_router(scheduling.router, prefix=API_PREFIX)
app.include_router(orders.router, prefix=API_PREFIX)
app.include_router(products.router, prefix=API_PREFIX)
app.include_router(quotations.router, prefix=API_PREFIX)
app.include_router(properties.router, prefix=API_PREFIX)
app.include_router(cases.router, prefix=API_PREFIX)
app.include_router(signals.router, prefix=API_PREFIX)
app.include_router(queue.router, prefix=API_PREFIX)
app.include_router(capabilities.router, prefix=API_PREFIX)
app.include_router(insurance_claims.router, prefix=API_PREFIX)
app.include_router(integrations.router, prefix=API_PREFIX)
app.include_router(public_api.router, prefix=API_PREFIX)
app.include_router(escalations.router, prefix=API_PREFIX)
app.include_router(justdial.router, prefix=API_PREFIX)
app.include_router(indiamart.router, prefix=API_PREFIX)
app.include_router(zoho.router, prefix=API_PREFIX)
app.include_router(receivables.router, prefix=API_PREFIX)
app.include_router(export.router, prefix=API_PREFIX)
app.include_router(kiosk.router, prefix=API_PREFIX)
app.include_router(trust.router, prefix=API_PREFIX)
app.include_router(web_chat.router, prefix=API_PREFIX)
app.include_router(ai_actions.router, prefix=API_PREFIX)
app.include_router(team_requests.router, prefix=API_PREFIX)
app.include_router(feedback.router, prefix=API_PREFIX)
app.include_router(widget.router, prefix=API_PREFIX)
app.include_router(team.router, prefix=API_PREFIX)
app.include_router(routing_rules.router, prefix=API_PREFIX)
app.include_router(team_activity.router, prefix=API_PREFIX)
app.include_router(gmail_channel.router, prefix=API_PREFIX)
app.include_router(flows.router, prefix=API_PREFIX)
app.include_router(canned_responses.router, prefix=API_PREFIX)
app.include_router(push.router, prefix=API_PREFIX)
app.include_router(owner.router, prefix=API_PREFIX)
app.include_router(commands.router, prefix=API_PREFIX)

# Webhooks sit at the root, not under the API prefix: the URL is
# registered with Meta and changing it later means reconfiguring every
# connected business.
app.include_router(webhooks.router)
app.include_router(justdial.public)
app.include_router(indiamart.public)
app.include_router(lead_forms.router, prefix=API_PREFIX)
app.include_router(lead_sources.router, prefix=API_PREFIX)
app.include_router(lead_sources.public)
app.include_router(leads_import.router, prefix=API_PREFIX)
app.include_router(email_leads.router, prefix=API_PREFIX)
app.include_router(leads.router, prefix=API_PREFIX)
app.include_router(email_leads.public)

# Same reasoning - a Flow's data_exchange endpoint_uri is registered with
# Meta directly, per flow, not something the frontend ever calls.
app.include_router(flow_exchange.router)

# The onboarding screen sits at the root too: Meta's Embedded Signup
# requires the page that opens the dialog to be on an allowlisted origin,
# and a short path is what gets pasted into their settings.
app.include_router(onboarding.router)
app.include_router(dashboard.router)

# The widget's own JS bundle sits at the root too, same reasoning as
# onboarding above - a short, memorable URL is what gets pasted into a
# clinic's own <script src> tag.
app.include_router(widget_asset.router)

# Voice runs as its own real process (services/voice/main.py, port 8100) -
# a call holds its WebSocket open for the call's length and cannot share a
# deploy cycle with the HTTP API. This process only forwards to it: the free
# ngrok plan gives one public domain, and this is the one already wired into
# Plivo/Meta, so the API is what has to sit in front. See voice_proxy.py.
app.include_router(voice_proxy.router)


@app.get("/health", tags=["ops"])
async def health() -> JSONResponse:
    """Liveness plus a real dependency check, for the load balancer."""
    db_ok = await check_db_connection()
    return JSONResponse(
        status_code=200 if db_ok else 503,
        content={
            "status": "ok" if db_ok else "degraded",
            "version": settings.app_version,
            "environment": settings.environment,
            "database": db_ok,
        },
    )
