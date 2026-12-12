"""Inbound text messages from Twilio. Every request must carry a valid X-Twilio-Signature."""
from __future__ import annotations

import os
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from tmap.kernel import bus
from tmap.kernel.messaging import verify_twilio_signature

MAX_BODY = 20_000
EMPTY_REPLY = '<?xml version="1.0" encoding="UTF-8"?><Response/>'


def build_twilio_router(session_factory, registry, company_id: int) -> APIRouter:
    router = APIRouter()

    @router.post("/hooks/twilio/sms")
    async def inbound_sms(request: Request):
        token = (os.environ.get("TMAP_TWILIO_AUTH_TOKEN") or "").strip()
        public = (os.environ.get("TMAP_PUBLIC_URL") or "").strip().rstrip("/")
        if not token or not public:
            raise HTTPException(403, "not configured")
        raw = await request.body()
        if len(raw) > MAX_BODY:
            raise HTTPException(413, "request too large")
        params = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
        url = public + request.url.path + (f"?{request.url.query}" if request.url.query else "")
        if not verify_twilio_signature(token, url, params, request.headers.get("X-Twilio-Signature", "")):
            raise HTTPException(403, "invalid signature")
        sender = (params.get("From") or [""])[0].strip()
        text = (params.get("Body") or [""])[0]
        if sender:
            with session_factory() as s:
                registry.get("outreach").record_reply(s, company_id, sender, text)
                s.commit()
                bus.run_cycle(s, registry, in_request=True)
        return Response(EMPTY_REPLY, media_type="text/xml")

    return router
