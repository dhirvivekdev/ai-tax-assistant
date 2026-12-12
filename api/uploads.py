"""
api/uploads.py

Reads an uploaded Form 16 / salary-slip PDF into a DRAFT profile. Shared by the plain
upload endpoint and the chat upload, so the size limit and PDF checks live in one place.
Nothing here is saved: the parser is heuristic, so the user confirms the figures first.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from fastapi import HTTPException, UploadFile

MAX_UPLOAD_BYTES = 10 * 1024 * 1024


async def read_form16(file: UploadFile) -> dict[str, Any]:
    data = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File too large (10 MB limit)")
    if not data.startswith(b"%PDF"):
        raise HTTPException(status_code=415, detail="Only PDF files are supported")

    from parsing.form16 import ALWAYS_ASK, describe_prefill, prefill_profile

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "upload.pdf"      # our own name; never trust the client's filename
        path.write_bytes(data)
        try:
            profile, found = prefill_profile(path)
        except Exception as exc:             # corrupt / encrypted PDF
            raise HTTPException(status_code=422, detail=f"Could not read the PDF: {exc}") from exc

    return {
        "needs_confirmation": True,
        "detected": {k: str(v) for k, v in found.items()},
        "summary": describe_prefill(found),
        "draft_profile": profile.model_dump(mode="json"),
        "still_need_to_ask": ALWAYS_ASK,
    }
