"""
api/chat.py

HTTP endpoints for the web chat. They drive the same `run_turn` loop as the terminal
REPL and add one thing the page needs: each reply comes back with the raw engine
results produced during that turn. The page draws its results panel from those, so
every figure in the panel is the engine's own, never the model's text.

Conversation history lives in the state store (api/state.py): memory, or Redis shared
by every copy of the app. The system prompt is not stored with it but added on each
load, so a deploy that changes the prompt also applies to chats already under way. The
collected profile is saved in the database, so if the history is lost (restart, Redis
wiped, chat expired) the session resumes from its saved details.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, UploadFile
from pydantic import BaseModel, Field

from assistant.conversation import (
    _client,
    _config,
    is_daily_limit,
    document_message,
    message_text,
    new_conversation,
    run_turn,
)
from assistant import telemetry
from engine import TaxProfile

from . import db, state
from .accounts import current_user, owned_session
from .security import limit_messages
from .uploads import read_form16

router = APIRouter(prefix="/chat", tags=["chat"])

BUSY = ("This chat is still answering your previous message. Wait for that reply, "
        "then send this again.")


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
def start_chat(user: dict | None = Depends(current_user)) -> dict:
    # A signed-in user's chat is theirs: only they can continue it, and it goes with
    # their account (download, delete). Otherwise it is anonymous, as before.
    session_id = db.create_session(user["id"] if user else None)
    state.current().save_chat(session_id, [], None)
    return {"session_id": session_id}


@router.post("/{session_id}/messages", dependencies=[Depends(limit_messages)])
def send_message(session_id: str, body: ChatMessage, user: dict | None = Depends(current_user)) -> dict:
    return _turn(session_id, {"role": "user", "content": body.message}, user)


@router.post("/{session_id}/form16", dependencies=[Depends(limit_messages)])
async def upload_form16(session_id: str, file: UploadFile, user: dict | None = Depends(current_user)) -> dict:
    owned_session(session_id, user)
    parsed = await read_form16(file)
    message = document_message(parsed["summary"], parsed["draft_profile"], parsed["still_need_to_ask"])
    # run_turn blocks on the network, so hand it to a worker thread.
    from starlette.concurrency import run_in_threadpool
    reply = await run_in_threadpool(_turn, session_id, message, user)
    return {**reply, "document": parsed}


def _require_session(session_id: str) -> dict:
    session = db.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return session


def _history(session_id: str, session: dict, store: state.State) -> tuple[list[Any], dict[str, Any] | None]:
    """(messages starting with the system prompt, profile the model last saw). Rebuilt
    from the saved profile when the stored history is gone."""
    messages = new_conversation()
    stored = store.load_chat(session_id)
    if stored is not None:
        history, seen = stored
        return messages + history, seen
    if session["profile"]:
        messages.append({"role": "user", "content": f"Resuming. My saved details: {json.dumps(session['profile'])}"})
        return messages, _normal(session["profile"])
    return messages, None


def _normal(profile: dict[str, Any]) -> dict[str, Any]:
    """A profile in one canonical JSON shape, so two copies can be compared."""
    return TaxProfile.model_validate(profile).model_dump(mode="json")


def _turn(session_id: str, user_message: dict[str, str], user: dict | None = None) -> dict:
    owned_session(session_id, user)
    store = state.current()
    # Model and tool calls made during this turn are recorded against this session, so
    # erasing the session can erase them too (assistant/telemetry.py).
    token = telemetry.session_id.set(session_id)
    try:
        # One turn at a time per chat, across every copy of the app, or the history
        # interleaves. Read everything only once the lock is held: the previous turn
        # may have just changed it.
        with store.lock(session_id):
            return _locked_turn(session_id, user_message, store)
    except state.ChatBusy:
        raise HTTPException(status_code=409, detail=BUSY) from None
    finally:
        telemetry.session_id.reset(token)


def _locked_turn(session_id: str, user_message: dict[str, str], store: state.State) -> dict:
    session = _require_session(session_id)
    messages, seen = _history(session_id, session, store)
    results: list[dict[str, Any]] = []

    def persist(name: str, arguments: dict[str, Any], result: dict[str, Any]) -> None:
        entry: dict[str, Any] = {"tool": name, "result": result}
        if "profile" in arguments:
            profile = _normal(arguments["profile"])
            entry["profile"] = profile          # what the engine was given, for the page
            db.save_profile(session_id, profile)
            db.save_result(session_id, result)
            db.record_calculation(name, profile, result, source="chat", session_id=session_id,
                                  regime=arguments.get("regime"))
        results.append(entry)

    # The details form on the page can change the saved profile between messages.
    # If the model has not seen the current version, tell it before the user's message.
    saved = session["profile"]
    if saved and _normal(saved) != seen:
        messages.append({"role": "user", "content": (
            "I have updated my details in the form. Use exactly these from now on: "
            + json.dumps(_normal(saved)))})
    messages.append(user_message)
    try:
        run_turn(messages, client=llm_client(), on_tool=persist)
    except Exception as exc:
        # Nothing is saved, so the stored history stays as it was and the user can retry.
        raise HTTPException(status_code=502, detail=_explain(exc)) from exc
    latest = db.get_session(session_id)["profile"]
    store.save_chat(session_id, messages[1:], _normal(latest) if latest else seen)
    return {"reply": message_text(messages[-1]), "results": results}


def _explain(exc: Exception) -> str:
    """A message the chat page can show as is."""
    status = getattr(exc, "status_code", None)
    wait = _retry_after(str(exc))
    if status == 429 and is_daily_limit(exc):
        return ("The AI has used up today's free allowance"
                + (f"; it frees up again in about {wait}" if wait else "")
                + ". The Your details form still works: it uses the tax engine, not the AI.")
    if status in (413, 429):
        return ("The AI provider's per-minute limit was reached. Try again in "
                + (f"about {wait}" if wait else "a minute") + ".")
    if status == 401:
        return "The AI provider rejected the API key. Check LLM_API_KEY in .env and restart the server."
    if status == 504:
        return ("The assistant took too long on this message, so it stopped. Nothing was lost: "
                "send it again, or use the Your details form, which does not need the AI.")
    if status in (500, 502, 503) or type(exc).__name__ in ("APIConnectionError", "APITimeoutError"):
        return "The AI provider is not answering right now. Try again in a minute; the Your details form still works."
    return f"The language model call failed: {exc}"


def _retry_after(text: str) -> str:
    """Turn Groq's "try again in 7m43.104s" into "8 minutes"."""
    m = re.search(r"try again in (?:(\d+)h)?(?:(\d+)m)?(?:([\d.]+)s)?", text)
    if not m or not any(m.groups()):
        return ""
    seconds = int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + float(m.group(3) or 0)
    if seconds < 90:
        return f"{max(1, round(seconds))} seconds"
    minutes = math.ceil(seconds / 60)
    if minutes < 90:
        return f"{minutes} minutes"
    return f"{round(minutes / 60)} hours"
