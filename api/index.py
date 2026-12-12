"""Vercel serverless entrypoint. All /api/* requests are routed here (see vercel.json)."""

import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from app.main import app as _app
    _error = ""
except Exception:  # pragma: no cover - shows why a deploy is broken instead of a blank 500
    _app, _error = None, traceback.format_exc()


async def _startup_failed(scope, receive, send):
    if scope["type"] != "http":
        return
    await send({"type": "http.response.start", "status": 500,
                "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
    await send({"type": "http.response.body", "body": ("Startup failed:\n" + _error).encode()})


app = _app or _startup_failed
