"""
api/observability.py

Seeing what the running system does, without collecting what users said.

1. REQUEST IDS. Every request gets an id (or keeps a well-formed one it arrived with in
   X-Request-ID). It is returned in the response header and attached to every log line
   and telemetry row the request causes, so one id finds everything about one request.
   When a user reports "it failed", the id on their error ties it to the logs.

2. STRUCTURED LOGS. One JSON object per line on stdout (Docker keeps it; see
   compose.prod.yaml for the size cap). JSON instead of free text, because tools and
   people can then filter by field: all requests slower than 2 s, every 5xx, one id.

3. PRIVACY BY ALLOW-LIST. The formatter writes only fields named in ALLOWED_FIELDS.
   Anything else passed to a log call is dropped, so a careless `extra={"profile": ...}`
   cannot leak someone's salary. Exceptions are logged as their type and stack frames,
   never their message (a validation error's message repeats the input it rejected).
   Session ids are never logged: for anonymous chats the id IS the key to the chat. The
   access log therefore uses the route TEMPLATE (/chat/{session_id}/messages), not the
   real path.

4. TELEMETRY SINKS. The events from assistant/telemetry.py go to the log and to the
   llm_calls / tool_calls tables. `python -m api.observability` prints a summary.
"""

from __future__ import annotations

import json
import logging
import re
import socket
import sys
import time
import traceback
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from assistant import telemetry

INSTANCE = socket.gethostname()        # which app copy wrote the line (its container id)

ALLOWED_FIELDS = {
    # requests
    "request_id", "method", "route", "status", "duration_ms",
    # telemetry
    "kind", "model", "purpose", "outcome", "attempt", "status_code", "error_type", "latency_ms",
    "prompt_tokens", "completion_tokens", "total_tokens", "tool", "ok",
    "action", "reason", "count",
    # errors and health
    "frames", "checks",
}

_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

log = logging.getLogger("app")


def frames_of(exc: BaseException, limit: int = 12) -> list[str]:
    """Where an exception happened, as "file.py:line function" entries, without the
    exception's message or any variable's value."""
    tb = traceback.extract_tb(exc.__traceback__)[-limit:]
    return [f"{f.filename.replace(chr(92), '/').rsplit('/', 1)[-1]}:{f.lineno} {f.name}" for f in tb]


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
            "instance": INSTANCE,
        }
        rid = telemetry.request_id.get()
        if rid:
            entry["request_id"] = rid
        for key, value in record.__dict__.items():
            if key in ALLOWED_FIELDS and value is not None:
                entry[key] = value
        if record.exc_info and record.exc_info[1] is not None:
            entry["error_type"] = type(record.exc_info[1]).__name__
            entry["frames"] = frames_of(record.exc_info[1])
        return json.dumps(entry, default=str)


class _StdoutHandler(logging.StreamHandler):
    """Writes to whatever sys.stdout is at the moment of writing (test runners swap it),
    instead of the stream that was current when logging was set up."""

    @property
    def stream(self) -> Any:  # type: ignore[override]
        return sys.stdout

    @stream.setter
    def stream(self, value: Any) -> None:
        pass


def configure_logging(level: str = "INFO") -> logging.Handler:
    """Send the app's and uvicorn's logs through the JSON formatter. Safe to call again."""
    handler = _StdoutHandler()
    handler.setFormatter(JsonFormatter())
    for name in ("app", "uvicorn", "uvicorn.error"):
        logger = logging.getLogger(name)
        logger.handlers = [handler]
        logger.setLevel(level)
        logger.propagate = False
    # uvicorn's own access log prints raw paths, which contain session ids; ours replaces it.
    logging.getLogger("uvicorn.access").disabled = True
    return handler


def install_sinks() -> Callable[[], None]:
    """Start sending telemetry to the log and the database; returns the function that
    stops it. Called when the app starts and undone when it stops."""
    removers = [telemetry.add_sink(_log_sink), telemetry.add_sink(_db_sink)]
    return lambda: [remove() for remove in removers] and None


def _log_sink(event: telemetry.Event) -> None:
    fields = telemetry.as_dict(event)
    fields.pop("session_id", None)                 # never in logs (see the module docstring)
    fields.pop("request_id", None)                 # the formatter adds it from the context
    failed = fields.get("outcome") == "error" or fields.get("ok") is False or fields.get("action") == "fallback"
    level = logging.WARNING if failed else logging.INFO
    log.log(level, fields["kind"], extra=fields)


def _db_sink(event: telemetry.Event) -> None:
    from . import db

    fields = telemetry.as_dict(event)
    if isinstance(event, telemetry.ModelCall):
        db.record_llm_call(fields)
    elif isinstance(event, telemetry.ToolCall):
        db.record_tool_call(fields)
    # TurnEvents go to the log only: they are rare, and a table for them can wait until
    # the admin dashboard (Phase 7) needs one.


def route_of(request: Request) -> str:
    """The route template that matched (/chat/{session_id}/messages), or the path with any
    id-looking part replaced, for requests no route matched."""
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    return path if path else _UUID.sub("{id}", request.url.path)


async def request_context(request: Request, call_next: Callable) -> Response:
    """Middleware: request id in, timing, one access-log line out, and a safe 500 for
    anything nothing else caught."""
    incoming = request.headers.get("x-request-id", "")
    rid = incoming if _REQUEST_ID.match(incoming) else uuid.uuid4().hex
    token = telemetry.request_id.set(rid)
    started = time.perf_counter()
    try:
        try:
            response = await call_next(request)
        except Exception as exc:  # noqa: BLE001 - the last line of defence
            log.error("unhandled error", exc_info=exc,
                      extra={"method": request.method, "route": route_of(request)})
            # The user gets the id to quote, not the exception text (which can contain
            # their own input).
            response = JSONResponse({"detail": "Something went wrong on our side. Please try again.",
                                     "request_id": rid}, status_code=500)
        duration = round((time.perf_counter() - started) * 1000, 1)
        response.headers["X-Request-ID"] = rid
        if request.url.path not in ("/health", "/ready"):      # health checks every few seconds are noise
            level = logging.WARNING if response.status_code >= 500 else logging.INFO
            log.log(level, "request", extra={"method": request.method, "route": route_of(request),
                                             "status": response.status_code, "duration_ms": duration})
        return response
    finally:
        telemetry.request_id.reset(token)


def main() -> None:   # pragma: no cover - a convenience for people, exercised by hand
    """python -m api.observability [hours]: what the assistant did lately, as JSON."""
    from assistant.conversation import load_env_file
    from . import db

    load_env_file()
    hours = int(sys.argv[1]) if len(sys.argv) > 1 else 24
    print(json.dumps(db.telemetry_summary(hours, telemetry.prices_from_env()), indent=2))


if __name__ == "__main__":
    main()
