"""Streaming request-body limits (pure ASGI).

A size check inside a request handler runs *after* the framework has parsed and
buffered the body, and a header check trusts a ``Content-Length`` that a chunked
request simply leaves out. This middleware wraps ``receive`` instead, counting
bytes as they arrive and refusing the request the moment the cap is crossed, so
the server never holds more than one cap's worth of an abusive body.

Limits are per route class: the run-creation endpoint accepts reference uploads
(``files x bytes-per-file``); every other API route takes small JSON.
"""
from __future__ import annotations

import json
import re
from typing import Any, Awaitable, Callable

from ..config import settings

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]

_UPLOAD_ROUTE = re.compile(r"^/api/projects/[^/]+/runs/?$")
#: Multipart framing (boundaries, headers, form fields) on top of the file bytes.
_MULTIPART_OVERHEAD = 1024 * 1024


def limit_for(method: str, path: str) -> int | None:
    """Byte cap for a request, or ``None`` when the route is not size-limited."""
    if not path.startswith("/api/"):
        return None
    if method in ("GET", "HEAD", "OPTIONS", "DELETE"):
        return settings.governance.max_json_body_bytes
    gov = settings.governance
    if method == "POST" and _UPLOAD_ROUTE.match(path):
        return gov.max_upload_bytes_per_file * gov.max_upload_files_per_request + _MULTIPART_OVERHEAD
    return gov.max_json_body_bytes


class BodyLimitMiddleware:
    def __init__(self, app: Callable[[Scope, Receive, Send], Awaitable[None]]) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = limit_for(scope.get("method", "GET"), scope.get("path", ""))
        if limit is None:
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}
        declared = headers.get("content-length")
        if declared is not None:
            try:
                if int(declared) > limit:
                    await self._reject(send, limit)
                    return
            except ValueError:
                await self._reject(send, limit, status=400, message="invalid content-length")
                return

        received = 0
        exceeded = False
        rejected = False

        async def counting_receive() -> dict[str, Any]:
            # Past the cap the application is told the client went away: it stops
            # reading, and whatever error it turns that into (FastAPI renders a
            # form-parse failure as a 400) is replaced by the 413 below.
            nonlocal received, exceeded
            if exceeded:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b"") or b"")
                if received > limit:
                    exceeded = True
                    return {"type": "http.disconnect"}
            return message

        async def tracking_send(message: dict[str, Any]) -> None:
            nonlocal rejected
            if exceeded:
                if not rejected:
                    rejected = True
                    await self._reject(send, limit)
                return
            await send(message)

        await self.app(scope, counting_receive, tracking_send)
        if exceeded and not rejected:
            await self._reject(send, limit)

    @staticmethod
    async def _reject(send: Send, limit: int, status: int = 413,
                      message: str = "request body too large") -> None:
        body = json.dumps({"error": "payload_too_large" if status == 413 else "bad_request",
                           "message": message, "limit_bytes": limit if status == 413 else None}
                          ).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode()),
                                (b"connection", b"close")]})
        await send({"type": "http.response.body", "body": body})
