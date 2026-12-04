"""Same-origin write guard for the dashboard and the Ops admin page.

Failure is always 403 ``{"detail": "csrf"}``. Callers that have their own
owner gate (Basic auth, or the admin tunnel check) run that gate first.
"""

from __future__ import annotations

from urllib.parse import urlparse

from fastapi import HTTPException, Request


def _host_matches(source: str, host: str) -> bool:
    try:
        netloc = urlparse(source).netloc.lower()
    except ValueError:  # e.g. "http://[" is never same-origin
        return False
    return bool(netloc) and netloc == host


def require_admin_csrf(request: Request) -> None:
    """Require the admin header, a JSON body, and a same-origin Origin or Referer."""
    if (request.headers.get("x-jarvise-admin") or "").strip() != "1":
        raise HTTPException(status_code=403, detail="csrf")
    ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if ctype != "application/json":
        raise HTTPException(status_code=403, detail="csrf")
    host = (request.headers.get("host") or "").strip().lower()
    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    source = origin if origin else referer
    if not host or not source or not _host_matches(source, host):
        raise HTTPException(status_code=403, detail="csrf")
