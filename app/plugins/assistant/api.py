"""Ask Coldbook's endpoints. Every one refuses while the plugin is off, and from a phone unless allowed."""
from __future__ import annotations

import json
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, SecretStr
from sqlmodel import Session, select

from app import plugins
from app.api.auth import require_recent_auth
from app.db import get_engine, get_session
from app.models import AssistantConversation, AssistantMessage
from app.platform_info import P
from app.plugins.assistant import antsetup, loop, service

router = APIRouter()


def _remote(request: Request) -> bool:
    return bool(getattr(request.state, "remote", False))


def _guard(request: Request, s: Session) -> None:
    if not plugins.is_on(s, service.PLUGIN):
        raise HTTPException(403, "Ask Coldbook is off. Turn it on in Settings → Plugins.")
    if _remote(request) and not service.phone_allowed(s):
        raise HTTPException(403, "Ask Coldbook works only on the computer Coldbook runs on. You can allow it from "
                                 "your phone in Settings → Plugins → Ask Coldbook, on that computer.")


@router.get("/api/assistant/status")
def status(request: Request, s: Session = Depends(get_session)):
    return service.status(s, _remote(request))


class AssistantSettings(BaseModel):
    api_key: SecretStr | None = Field(default=None, max_length=400)  # never logged or echoed
    model: str | None = Field(default=None, max_length=80)
    cap_usd: float | None = None
    keep_days: int | None = None
    phone: bool | None = None
    auth: Literal["key", "ant"] | None = None


@router.put("/api/settings/assistant")
def put_settings(body: AssistantSettings, request: Request, s: Session = Depends(get_session)):
    """The key (to the Keychain, never returned), the model, the monthly cap, how long to keep conversations, and
    whether a phone may use it, and whether to use the key or the person's own `ant auth login`. The key, the phone
    switch and turning on the ant sign-in need a fresh password or passkey, from this computer."""
    if body.api_key is not None or body.phone or body.auth == "ant":
        if _remote(request):
            raise HTTPException(403, "Change this on the computer Coldbook runs on.")
        require_recent_auth(request)
    try:
        if body.api_key is not None:
            service.save_key(body.api_key.get_secret_value())
        if "model" in body.model_fields_set:
            service.set_model(s, body.model)
        if body.cap_usd is not None:
            service.set_cap(s, body.cap_usd)
        if body.keep_days is not None:
            service.set_keep_days(s, body.keep_days)
        if body.phone is not None:
            service.set_phone(s, body.phone)
        if body.auth is not None:
            service.set_auth(s, body.auth)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    except Exception:
        raise HTTPException(503, f"The {P['keystore']} could not be written") from None
    return service.status(s, _remote(request))


@router.post("/api/assistant/ant-check")
def ant_check(request: Request, s: Session = Depends(get_session)):
    """Asks ant for a fresh token to see whether the sign-in works. Says yes or no; the token never leaves here."""
    _guard(request, s)
    if _remote(request):
        raise HTTPException(403, "Check this on the computer Coldbook runs on.")
    from app import demo

    if demo.ACTIVE:
        return {"ok": False, "error": "Demo mode doesn't use a sign-in."}
    try:
        service.ant_token(fresh=True)
    except service.AntError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "error": None}


def _setup_guard(request: Request, s: Session) -> None:
    _guard(request, s)
    if _remote(request):
        raise HTTPException(403, "Set this up on the computer Coldbook runs on.")
    from app import demo

    if demo.ACTIVE:
        raise HTTPException(403, "Demo mode doesn't use a sign-in.", headers={"X-Demo": "blocked"})


@router.get("/api/assistant/ant-setup")
def ant_setup_status(request: Request, s: Session = Depends(get_session)):
    """Whether ant is installed, and how the one-click install and browser sign-in are going."""
    _setup_guard(request, s)
    return antsetup.status()


@router.post("/api/assistant/ant-install")
def ant_install(request: Request, s: Session = Depends(get_session)):
    """Installs Anthropic's ant CLI in the background (Anthropic's own installer; see antsetup.py). It puts a
    program on this computer, so it needs a fresh password or passkey."""
    _setup_guard(request, s)
    require_recent_auth(request)
    return antsetup.start_install()


@router.post("/api/assistant/ant-login")
def ant_login(request: Request, s: Session = Depends(get_session)):
    """Starts `ant auth login` and returns the Console's sign-in page for the browser to open. Coldbook never sees
    the password or the token; ant keeps the sign-in."""
    _setup_guard(request, s)
    try:
        return antsetup.start_login()
    except antsetup.SetupError as exc:
        raise HTTPException(409, str(exc)) from None


@router.delete("/api/settings/assistant/key")
def delete_key(request: Request, s: Session = Depends(get_session)):
    service.remove_key()
    return service.status(s, _remote(request))


class Ask(BaseModel):
    question: str = Field(min_length=1, max_length=loop.QUESTION_MAX)
    conversation_id: int | None = None
    view: str = Field(default="all", max_length=200)
    page: str | None = Field(default=None, max_length=40)


@router.post("/api/assistant/chat")
def chat(body: Ask, request: Request, s: Session = Depends(get_session)):
    """The answer as Server-Sent Events (see loop.py for the events)."""
    _guard(request, s)
    view = body.view if body.view in ("all", "mine") or body.view.startswith("ent:") else "all"
    if body.conversation_id is not None and s.get(AssistantConversation, body.conversation_id) is None:
        raise HTTPException(404, "That conversation is gone. Start a new chat.")
    service.sweep(s)

    def events():
        with Session(get_engine()) as s2:  # its own session: the stream outlives the request's
            for ev in loop.answer(s2, body.question, body.conversation_id, view, body.page):
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@router.post("/api/assistant/stop/{run_id}")
def stop(run_id: str, request: Request, s: Session = Depends(get_session)):
    _guard(request, s)
    return {"stopped": loop.stop(run_id)}


def _message_view(m: AssistantMessage) -> dict:
    try:
        steps = json.loads(m.steps or "[]")
    except ValueError:
        steps = []
    return {"id": m.id, "role": m.role, "text": m.text, "view": m.view, "status": m.status, "steps": steps,
            "cost_usd": round(m.cost_usd, 4), "tokens": m.input_tokens + m.cache_read_tokens + m.cache_write_tokens
            + m.output_tokens, "has_sent": bool(m.sent), "created_at": m.created_at.isoformat()}


@router.get("/api/assistant/conversations")
def conversations(request: Request, s: Session = Depends(get_session)):
    _guard(request, s)
    service.sweep(s)
    rows = s.exec(select(AssistantConversation).order_by(AssistantConversation.updated_at.desc()).limit(200)).all()
    return {"conversations": [{"id": c.id, "title": c.title, "updated_at": c.updated_at.isoformat(), "model": c.model}
                              for c in rows], "keep_days": service.keep_days(s)}


@router.get("/api/assistant/conversations/{cid}")
def conversation(cid: int, request: Request, s: Session = Depends(get_session)):
    _guard(request, s)
    c = s.get(AssistantConversation, cid)
    if c is None:
        raise HTTPException(404, "Conversation not found")
    msgs = s.exec(select(AssistantMessage).where(AssistantMessage.conversation_id == cid)
                  .order_by(AssistantMessage.id)).all()
    return {"id": c.id, "title": c.title, "model": c.model, "messages": [_message_view(m) for m in msgs]}


@router.delete("/api/assistant/conversations/{cid}")
def delete_conversation(cid: int, request: Request, s: Session = Depends(get_session)):
    _guard(request, s)
    if not service.delete_conversation(s, cid):
        raise HTTPException(404, "Conversation not found")
    return {"deleted": cid}


@router.get("/api/assistant/messages/{mid}/sent")
def sent(mid: int, request: Request, s: Session = Depends(get_session)):
    """Exactly what left this computer for one answer: the system prompt, the question and every tool result."""
    _guard(request, s)
    m = s.get(AssistantMessage, mid)
    if m is None or not m.sent:
        raise HTTPException(404, "Nothing recorded for this answer")
    return json.loads(m.sent)
