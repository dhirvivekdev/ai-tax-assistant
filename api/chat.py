"""
api/chat.py

HTTP endpoints for the web chat. They drive the same `run_turn` loop as the terminal
REPL and add one thing the page needs: each reply comes back with the raw engine
results produced during that turn. The page draws its results panel from those, so
every figure in the panel is the engine's own, never the model's text.

Conversation history is kept in memory (it holds SDK message objects and is only
useful while the server runs). The collected profile is persisted to SQLite, so after
a restart a session resumes from its saved details, like `python -m assistant.conversation <id>`.
"""

from __future__ import annotations

import json
import threading
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, UploadFile
from pydantic import BaseModel, Field

from assistant.conversation import (
    _client,
    _config,
    document_message,
    message_text,
    new_conversation,
    run_turn,
)
from engine import TaxProfile

from . import db
from .security import limit_messages
from .uploads import read_form16

router = APIRouter(prefix="/chat", tags=["chat"])

_conversations: dict[str, list[Any]] = {}
_locks: dict[str, threading.Lock] = {}
_seen: dict[str, dict[str, Any]] = {}   # the profile the model last knew, per session
_registry_lock = threading.Lock()


def llm_client() -> Any:
    """The model client. A function so tests can swap in a fake one."""
    return _client()


class ChatMessage(BaseModel):
    message: str = Field(min_length=1, max_length=4000)


@router.get("/info")
def info() -> dict:
    base_url, _, model = _config()
    return {"model": model, "base_url": base_url}


@router.post("/sessions")
def start_chat() -> dict:
    session_id = db.create_session()
    with _registry_lock:
        _conversations[session_id] = new_conversation()
    return {"session_id": session_id}


@router.post("/{session_id}/messages", dependencies=[Depends(limit_messages)])
def send_message(session_id: str, body: ChatMessage) -> dict:
    return _turn(session_id, {"role": "user", "content": body.message})


@router.post("/{session_id}/form16", dependencies=[Depends(limit_messages)])
async def upload_form16(session_id: str, file: UploadFile) -> dict:
    _require_session(session_id)
    parsed = await read_form16(file)
    message = document_message(parsed["summary"], parsed["draft_profile"], parsed["still_need_to_ask"])
    # run_turn blocks on the network, so hand it to a worker thread.
    from starlette.concurrency import run_in_threadpool
    reply = await run_in_threadpool(_turn, session_id, message)
    return {**reply, "document": parsed}


def _require_session(session_id: str) -> dict:
    session = db.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return session


def _history(session_id: str, session: dict) -> tuple[list[Any], threading.Lock]:
    """This session's history and lock, rebuilt from the saved profile if the server
    restarted since the chat began."""
    with _registry_lock:
        if session_id not in _conversations:
            messages = new_conversation()
            if session["profile"]:
                messages.append({"role": "user", "content": f"Resuming. My saved details: {json.dumps(session['profile'])}"})
                _seen[session_id] = _normal(session["profile"])
            _conversations[session_id] = messages
        lock = _locks.setdefault(session_id, threading.Lock())
        return _conversations[session_id], lock


def _normal(profile: dict[str, Any]) -> dict[str, Any]:
    """A profile in one canonical JSON shape, so two copies can be compared."""
    return TaxProfile.model_validate(profile).model_dump(mode="json")


def _turn(session_id: str, user_message: dict[str, str]) -> dict:
    session = _require_session(session_id)
    messages, lock = _history(session_id, session)
    results: list[dict[str, Any]] = []

    def persist(name: str, arguments: dict[str, Any], result: dict[str, Any]) -> None:
        entry: dict[str, Any] = {"tool": name, "result": result}
        if "profile" in arguments:
            profile = _normal(arguments["profile"])
            entry["profile"] = profile          # what the engine was given, for the page
            db.save_profile(session_id, profile)
            db.save_result(session_id, result)
        results.append(entry)

    with lock:   # one turn at a time per chat, or the history interleaves
        start = len(messages)
        # The details form on the page can change the saved profile between messages.
        # If the model has not seen the current version, tell it before the user's message.
        saved = session["profile"]
        if saved and _normal(saved) != _seen.get(session_id):
            messages.append({"role": "user", "content": (
                "I have updated my details in the form. Use exactly these from now on: "
                + json.dumps(_normal(saved)))})
        messages.append(user_message)
        try:
            run_turn(messages, client=llm_client(), on_tool=persist)
        except Exception as exc:
            del messages[start:]   # leave the history as it was, so the user can retry
            raise HTTPException(status_code=502, detail=_explain(exc)) from exc
        latest = db.get_session(session_id)["profile"]
        if latest:
            _seen[session_id] = _normal(latest)
        return {"reply": message_text(messages[-1]), "results": results}


def _explain(exc: Exception) -> str:
    """A message the chat page can show as is."""
    status = getattr(exc, "status_code", None)
    if status in (413, 429):
        return ("The AI provider's free-tier rate limit was reached. Wait about a minute, "
                "then send your message again.")
    if status == 401:
        return "The AI provider rejected the API key. Check LLM_API_KEY in .env and restart the server."
    return f"The language model call failed: {exc}"
