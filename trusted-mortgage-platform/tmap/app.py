"""HTTP surface: public lead endpoint, health, staff sign-in and the admin API."""
from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select

from tmap.kernel.web import client_ip
from tmap.kernel.envfile import load_env
from tmap import bootstrap
from tmap.kernel import bus, storage
from tmap.kernel.db import make_engine, make_session_factory
from tmap.kernel.models import Delivery, Fault
from tmap.pods.access.routes import build_router
from tmap.pods.access.screens import build_screens
from tmap.pods.intake.screens import build_intake_screens
from tmap.pods.documents.screens import build_documents_screens
from tmap.pods.underwriting.screens import build_underwriting_screens
from tmap.pods.underwriting.consumer_screens import build_consumer_underwriting_screens
from tmap.pods.submission.screens import build_submission_screens
from tmap.pods.disclosures.screens import build_disclosures_screens
from tmap.pods.closing.screens import build_closing_screens
from tmap.pods.funding.screens import build_funding_screens
from tmap.pods.comp.screens import build_comp_screens
from tmap.pods.compliance.screens import build_licence_screens
from tmap.pods.access.readiness_screens import build_readiness_screens
from tmap.kernel import readiness
from tmap.pods.lenders.screens import build_lenders_screens
from tmap.pods.postclose.screens import build_postclose_screens
from tmap.pods.reporting.screens import build_reporting_screens
from tmap.pods.disclosures.threshold_screens import build_threshold_screens
from tmap.pods.portal.screens import build_portal_screens
from tmap.pods.portal.staff_screens import build_portal_staff_screens
from tmap.pods.partners.screens import build_partner_screens
from tmap.pods.partners.staff_screens import build_partner_staff_screens
from tmap.pods.capture.pod import LeadIn
from tmap.pods.site.routes import build_router as build_site_router
from tmap.pods.outreach.routes import build_twilio_router


def create_app(session_factory=None, registry=None) -> FastAPI:
    if session_factory is None:
        load_env()
        readiness.startup_check()
        storage.make_store()  # fail at start-up, not on the first upload, if storage is misconfigured
        engine = make_engine()
        bootstrap.init_db(engine)
        session_factory = make_session_factory(engine)
    registry = registry or bootstrap.build_registry()
    with session_factory() as s:
        company_id = bootstrap.ensure_company(s).id
    app = FastAPI(title="Trusted Mortgage Platform")

    @app.get("/api/health")
    def health():
        with session_factory() as s:
            return {
                "pods": [{"name": p.name, "version": p.version} for p in registry.pods()],
                "open_faults": s.scalar(select(func.count()).select_from(Fault)
                                        .where(Fault.resolved_at.is_(None))),
                "pending_deliveries": s.scalar(select(func.count()).select_from(Delivery)
                                               .where(Delivery.status == "pending")),
            }

    @app.post("/api/leads", status_code=202)
    def create_lead(lead: LeadIn, request: Request):
        with session_factory() as s:
            registry.get("capture").submit(s, company_id, lead,
                                           ip=client_ip(request))
            s.commit()
            bus.run_cycle(s, registry, in_request=True)
        # Same answer whatever happened, so the form reveals nothing to bots.
        return {"status": "received"}

    def _unsubscribe(token: str) -> bool:
        with session_factory() as s:
            found = registry.get("outreach").unsubscribe(s, token)
            s.commit()
            bus.run_cycle(s, registry, in_request=True)
        return found

    @app.get("/u/{token}", response_class=HTMLResponse)
    def unsubscribe_page(token: str):
        # A page with a button, so a mail scanner that opens the link opts nobody out.
        return ('<!doctype html><meta name="viewport" content="width=device-width">'
                '<title>Unsubscribe</title><body style="font-family:sans-serif;max-width:28rem;margin:3rem auto">'
                '<h1>Unsubscribe</h1><p>Stop all email and text messages from us.</p>'
                f'<form method="post" action="/api/unsubscribe/{token}"><button>Unsubscribe</button></form>')

    @app.post("/api/unsubscribe/{token}", response_class=HTMLResponse)
    def unsubscribe(token: str):
        _unsubscribe(token)  # same answer for an unknown link
        return "<!doctype html><title>Unsubscribed</title><p>You are unsubscribed. We will not contact you again.</p>"

    app.include_router(build_router(session_factory, registry, company_id))
    app.include_router(build_twilio_router(session_factory, registry, company_id))
    app.include_router(build_screens(session_factory, registry, company_id))
    app.include_router(build_intake_screens(session_factory, registry, company_id))
    app.include_router(build_documents_screens(session_factory, registry, company_id))
    app.include_router(build_underwriting_screens(session_factory, registry, company_id))
    app.include_router(build_consumer_underwriting_screens(session_factory, registry, company_id))
    app.include_router(build_submission_screens(session_factory, registry, company_id))
    app.include_router(build_disclosures_screens(session_factory, registry, company_id))
    app.include_router(build_closing_screens(session_factory, registry, company_id))
    app.include_router(build_funding_screens(session_factory, registry, company_id))
    app.include_router(build_comp_screens(session_factory, registry, company_id))
    app.include_router(build_licence_screens(session_factory, registry, company_id))
    app.include_router(build_readiness_screens(session_factory, registry, company_id))
    app.include_router(build_lenders_screens(session_factory, registry, company_id))
    app.include_router(build_postclose_screens(session_factory, registry, company_id))
    app.include_router(build_reporting_screens(session_factory, registry, company_id))
    app.include_router(build_threshold_screens(session_factory, registry, company_id))
    app.include_router(build_portal_staff_screens(session_factory, registry, company_id))
    app.include_router(build_portal_screens(session_factory, registry, company_id))
    app.include_router(build_partner_staff_screens(session_factory, registry, company_id))
    app.include_router(build_partner_screens(session_factory, registry, company_id))
    app.include_router(build_site_router(session_factory, registry, company_id))
    return app
