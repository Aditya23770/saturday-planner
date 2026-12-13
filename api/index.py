"""Vercel serverless entrypoint. All /api/* requests are routed here (see vercel.json)."""

import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from app.main import app as _app
except Exception:  # pragma: no cover - the traceback goes to the server log, never to the visitor
    _app = None
    print("Startup failed:\n" + traceback.format_exc(), file=sys.stderr)


async def _startup_failed(scope, receive, send):
    if scope["type"] != "http":
        return
    await send({"type": "http.response.start", "status": 500,
                "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
    await send({"type": "http.response.body", "body": b"The planner could not start. The server log has the details."})


app = _app or _startup_failed
