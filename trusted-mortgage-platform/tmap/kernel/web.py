"""Facts about a web request that depend on how the app is deployed.

Behind a reverse proxy or load balancer, the socket's peer is the proxy, and TLS ends there. Set
TMAP_TRUSTED_PROXY_HOPS to the number of proxies in front of the app (usually 1) and the client
address and scheme are read from X-Forwarded-For / X-Forwarded-Proto, taking the entry those
proxies appended. With it unset (the default) forwarded headers are ignored, because anyone could
send them.
"""
from __future__ import annotations

import os

from starlette.requests import Request


def _hops() -> int:
    try:
        return max(0, int(os.environ.get("TMAP_TRUSTED_PROXY_HOPS", "0")))
    except ValueError:
        return 0


def client_ip(request: Request) -> str | None:
    hops = _hops()
    if hops:
        chain = [p.strip() for p in request.headers.get("x-forwarded-for", "").split(",") if p.strip()]
        if len(chain) >= hops:
            return chain[-hops][:60]
    return request.client.host if request.client else None


def is_https(request: Request) -> bool:
    if _hops():
        proto = request.headers.get("x-forwarded-proto", "").split(",")[-1].strip().lower()
        if proto:
            return proto == "https"
    return request.url.scheme == "https"
