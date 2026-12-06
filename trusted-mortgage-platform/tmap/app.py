"""HTTP surface: public lead endpoint, health, staff sign-in and the admin API."""
from __future__ import annotations

from fastapi import FastAPI, Request
from sqlalchemy import func, select

from tmap import bootstrap
from tmap.kernel import bus
from tmap.kernel.db import make_engine, make_session_factory
from tmap.kernel.models import Delivery, Fault
from tmap.pods.access.routes import build_router
from tmap.pods.capture.pod import LeadIn


def create_app(session_factory=None, registry=None) -> FastAPI:
    if session_factory is None:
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
                                           ip=request.client.host if request.client else None)
            s.commit()
            bus.dispatch(s, registry)
        # Same answer whatever happened, so the form reveals nothing to bots.
        return {"status": "received"}

    app.include_router(build_router(session_factory, registry, company_id))
    return app
