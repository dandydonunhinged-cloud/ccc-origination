"""Staff sign-in and the admin API. Screens are built on top of these endpoints."""
from __future__ import annotations

import hmac
import os

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from sqlalchemy import select

from tmap.kernel.web import client_ip
from tmap.kernel import bus
from tmap.kernel.db import utcnow
from tmap.kernel.models import Company, Fault, OptimizationRun, Task, audit
from tmap.pods.access.pod import SESSION_HOURS, SignInError, can
from tmap.pods.crm.pod import Contact, Lead

COOKIE = "tmap_session"


class SignInBody(BaseModel):
    email: str
    password: str
    code: str | None = None


class CodeBody(BaseModel):
    code: str


class StageBody(BaseModel):
    stage: str


class MarketsBody(BaseModel):
    markets: list[dict]


def build_router(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter()
    access, crm = registry.get("access"), registry.get("crm")
    secure_cookie = os.environ.get("TMAP_INSECURE_COOKIES") != "1"

    def db():
        with session_factory() as s:
            yield s

    def signed_in(request: Request, s=Depends(db)):
        """Any valid session. State-changing requests must also carry the anti-forgery token."""
        found = access.authenticate(s, request.cookies.get(COOKIE))
        if found is None:
            raise HTTPException(401, "sign in required")
        user, staff_session = found
        if request.method not in ("GET", "HEAD"):
            sent = request.headers.get("x-csrf-token", "")
            if not hmac.compare_digest(sent, staff_session.csrf_token):
                raise HTTPException(403, "missing or wrong anti-forgery token")
        return s, user, staff_session

    def allowed(permission: str):
        def dep(ctx=Depends(signed_in)):
            s, user, staff_session = ctx
            if staff_session.must_enrol:
                raise HTTPException(403, "set up a second factor first")
            if not can(user, permission):
                raise HTTPException(403, "not permitted for your role")
            return s, user
        return dep

    def finish(s):
        s.commit()
        bus.run_cycle(s, registry, in_request=True)

    # -- sign-in -----------------------------------------------------------
    @router.post("/api/auth/sign-in")
    def sign_in(body: SignInBody, request: Request, response: Response, s=Depends(db)):
        ip = client_ip(request)
        try:
            raw, staff_session = access.sign_in(s, company_id, body.email, body.password, body.code, ip=ip)
        except SignInError:
            s.commit()  # keep the failed-attempt record and any lockout
            raise HTTPException(401, "sign-in failed")
        s.commit()
        response.set_cookie(COOKIE, raw, max_age=SESSION_HOURS * 3600, httponly=True, secure=secure_cookie,
                            samesite="strict", path="/")
        return {"csrf_token": staff_session.csrf_token, "must_enrol": staff_session.must_enrol}

    @router.post("/api/auth/sign-out")
    def sign_out(response: Response, ctx=Depends(signed_in)):
        s, _, staff_session = ctx
        access.sign_out(s, staff_session)
        s.commit()
        response.delete_cookie(COOKIE, path="/")
        return {"status": "signed out"}

    @router.get("/api/auth/me")
    def me(ctx=Depends(signed_in)):
        _, user, staff_session = ctx
        return {"email": user.email, "full_name": user.full_name, "role": user.role,
                "must_enrol": staff_session.must_enrol, "csrf_token": staff_session.csrf_token}

    @router.post("/api/auth/second-factor/begin")
    def begin_second_factor(ctx=Depends(signed_in)):
        s, user, _ = ctx
        try:
            out = access.begin_totp(s, user, issuer=s.get(Company, company_id).name)
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        s.commit()
        return out

    @router.post("/api/auth/second-factor/confirm")
    def confirm_second_factor(body: CodeBody, ctx=Depends(signed_in)):
        s, user, _ = ctx
        if not access.confirm_totp(s, user, body.code):
            s.commit()  # keep the failed-attempt count and any lockout
            raise HTTPException(400, "that code is not right")
        s.commit()
        return {"status": "second factor on"}

    # -- leads -------------------------------------------------------------
    @router.get("/api/admin/leads")
    def leads(route: str | None = None, stage: str | None = None, ctx=Depends(allowed("leads.read"))):
        s, user = ctx
        q = (select(Lead, Contact).join(Contact, Contact.id == Lead.contact_id)
             .where(Lead.company_id == user.company_id).order_by(Lead.score.desc(), Lead.id.desc()).limit(200))
        if route:
            q = q.where(Lead.route == route)
        if stage:
            q = q.where(Lead.stage == stage)
        return [{"id": l.id, "name": c.full_name, "email": c.email, "phone": c.phone, "state": l.state,
                 "segment": l.segment, "purpose": l.purpose, "source": l.source, "score": l.score,
                 "score_detail": l.score_detail, "route": l.route, "route_reason": l.route_reason,
                 "stage": l.stage, "created_at": l.created_at.isoformat()} for l, c in s.execute(q)]

    @router.post("/api/admin/leads/{lead_id}/stage")
    def set_stage(lead_id: int, body: StageBody, ctx=Depends(allowed("leads.write"))):
        s, user = ctx
        lead = s.get(Lead, lead_id)
        if lead is None or lead.company_id != user.company_id:
            raise HTTPException(404, "no such lead")
        try:
            crm.set_stage(s, lead, body.stage, actor=user.email)
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        finish(s)
        return {"id": lead.id, "stage": lead.stage}

    # -- tasks -------------------------------------------------------------
    @router.get("/api/admin/tasks")
    def tasks(include_done: bool = False, ctx=Depends(allowed("tasks.read"))):
        s, user = ctx
        q = select(Task).where((Task.company_id == user.company_id) | Task.company_id.is_(None))
        if not include_done:
            q = q.where(Task.done_at.is_(None))
        return [{"id": t.id, "pod": t.pod, "kind": t.kind, "title": t.title, "entity": t.entity,
                 "entity_id": t.entity_id, "due_at": t.due_at.isoformat() if t.due_at else None,
                 "done_at": t.done_at.isoformat() if t.done_at else None}
                for t in s.scalars(q.order_by(Task.due_at.is_(None), Task.due_at, Task.id).limit(500))]

    @router.post("/api/admin/tasks/{task_id}/done")
    def complete_task(task_id: int, ctx=Depends(allowed("tasks.write"))):
        s, user = ctx
        task = s.get(Task, task_id)
        if task is None or task.company_id not in (None, user.company_id):
            raise HTTPException(404, "no such task")
        if task.done_at is None:
            task.done_at = utcnow()
            audit(s, company_id=user.company_id, actor=user.email, entity="task", entity_id=task.id,
                  action="done")
            s.commit()
        return {"id": task.id, "done_at": task.done_at.isoformat()}

    # -- system health -----------------------------------------------------
    @router.get("/api/admin/faults")
    def faults(ctx=Depends(allowed("system.read"))):
        s, _ = ctx
        return [{"pod": f.pod, "check": f.check_name, "detail": f.detail, "occurrences": f.occurrences,
                 "resolution": f.resolution, "escalated": f.escalated,
                 "resolved_at": f.resolved_at.isoformat() if f.resolved_at else None}
                for f in s.scalars(select(Fault).order_by(Fault.id.desc()).limit(200))]

    @router.get("/api/admin/reviews")
    def reviews(ctx=Depends(allowed("system.read"))):
        s, _ = ctx
        return [{"pod": r.pod, "ran_at": r.ran_at.isoformat(), "findings": r.findings}
                for r in s.scalars(select(OptimizationRun).order_by(OptimizationRun.id.desc()).limit(100))]

    # -- markets -----------------------------------------------------------
    @router.get("/api/admin/markets")
    def markets(ctx=Depends(allowed("system.read"))):
        s, user = ctx
        return {"markets": access.markets(s, user.company_id)}

    @router.put("/api/admin/markets")
    def set_markets(body: MarketsBody, ctx=Depends(allowed("settings.write"))):
        s, user = ctx
        try:
            clean = access.set_markets(s, user, body.markets)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        finish(s)
        return {"markets": clean}

    return router
