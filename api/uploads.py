"""
api/uploads.py

Reads an uploaded Form 16 / salary-slip PDF into a DRAFT profile. Shared by the plain
upload endpoint and the chat upload, so the size limit and PDF checks live in one place.
Nothing here is saved: the parser is heuristic, so the user confirms the figures first.

Checks, cheapest first: size (10 MB, read no further), the PDF signature, password
protection, page count (MAX_PDF_PAGES, 20), and only then text extraction.

Parsing runs in a worker thread. The endpoints are `async`, so they run on the event
loop: the single thread that serves every request of this app copy in turn. pypdf is
ordinary blocking Python, and run directly on that thread it would freeze every other
request of this copy (chats, health checks) until the PDF was done.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

from fastapi import HTTPException, UploadFile
from starlette.concurrency import run_in_threadpool

MAX_UPLOAD_BYTES = 10 * 1024 * 1024


def max_pdf_pages() -> int:
    try:
        return max(1, int(os.environ.get("MAX_PDF_PAGES", 20)))
    except ValueError:
        return 20


def _parse(data: bytes) -> dict[str, Any]:
    """The blocking part: write the bytes to a private temp file and read it."""
    from parsing.form16 import ALWAYS_ASK, DocumentError, TooManyPages, describe_prefill, prefill_profile

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "upload.pdf"      # our own name; never trust the client's filename
        path.write_bytes(data)
        try:
            profile, found = prefill_profile(path, max_pages=max_pdf_pages())
        except TooManyPages as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except DocumentError as exc:         # password-protected
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:             # corrupt PDF: say so without echoing internals
            raise HTTPException(status_code=422, detail="Could not read this PDF. Is it a complete, "
                                                        "unprotected PDF file?") from exc
    return {
        "needs_confirmation": True,
        "detected": {k: str(v) for k, v in found.items()},
        "summary": describe_prefill(found),
        "draft_profile": profile.model_dump(mode="json"),
        "still_need_to_ask": ALWAYS_ASK,
    }


async def read_form16(file: UploadFile) -> dict[str, Any]:
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large (10 MB limit)")
    if not data.startswith(b"%PDF"):
        raise HTTPException(status_code=415, detail="Only PDF files are supported")
    return await run_in_threadpool(_parse, data)
