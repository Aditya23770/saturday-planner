"""Vercel serverless entrypoint. All /api/* requests are routed here (see vercel.json)."""

import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from app.main import app  # noqa: F401
except Exception:  # pragma: no cover - surfaces a broken deploy instead of a blank 500
    _error = traceback.format_exc()

    async def app(scope, receive, send):  # type: ignore[no-redef]
        if scope["type"] != "http":
            return
        await send({"type": "http.response.start", "status": 500,
                    "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
        await send({"type": "http.response.body", "body": ("Startup failed:\n" + _error).encode()})
