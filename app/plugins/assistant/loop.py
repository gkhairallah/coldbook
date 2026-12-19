"""One answer: send the question, run the tools the model asks for, repeat, stream the answer, store it all.

`answer()` is a generator of small event dicts that api.py turns into Server-Sent Events:
    {"type": "start", "conversation_id", "run_id"}
    {"type": "text", "text"}                         a piece of the answer as it is written
    {"type": "tool", "name", "summary"}              a tool started
    {"type": "tool_done", "name", "summary", "error", "ms"}
    {"type": "done", "status", "message_id", "cost_usd", "month_cost_usd"}
    {"type": "error", "message"}                     then done

Limits: 12 tool calls and 14 requests per answer, 3 minutes in all, the monthly cost cap before every request,
and Stop (a per-run flag set by POST /api/assistant/stop/{run_id}).
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid

from sqlmodel import Session, select

from app.models import AssistantConversation, AssistantMessage, utcnow
from app.plugins.assistant import prompt, providers, service, tools

log = logging.getLogger(__name__)

MAX_TOOL_CALLS = 12
MAX_REQUESTS = MAX_TOOL_CALLS + 2  # one tool per request, then the answer
MAX_SECONDS = 180
MAX_TOKENS = 16000
HISTORY = 20  # earlier messages of the conversation sent with a new question
QUESTION_MAX = 4000

_runs: dict[str, threading.Event] = {}
_runs_lock = threading.Lock()


def stop(run_id: str) -> bool:
    with _runs_lock:
        ev = _runs.get(run_id)
    if ev is None:
        return False
    ev.set()
    return True


def _history(s: Session, cid: int) -> list[dict]:
    """Earlier questions and answers, text only (earlier tool results are not sent again), alternating roles."""
    rows = s.exec(select(AssistantMessage).where(AssistantMessage.conversation_id == cid)
                  .order_by(AssistantMessage.id.desc()).limit(HISTORY)).all()[::-1]
    out: list[dict] = []
    for m in rows:
        text = (m.text or "").strip()
        if not text:
            continue
        if out and out[-1]["role"] == m.role:
            out[-1]["content"] += "\n\n" + text
        else:
            out.append({"role": m.role, "content": text})
    while out and out[0]["role"] != "user":
        out.pop(0)
    if out and out[-1]["role"] == "user":  # an unanswered question (stopped before any text)
        out.pop()
    return out


def make_provider(s: Session, stop_ev: threading.Event):
    from app import demo

    if demo.ACTIVE:
        return providers.Demo(stop_ev)
    if service.auth(s) == "ant":
        try:
            return providers.Anthropic(stop=stop_ev, token=service.ant_token())
        except service.AntError as exc:
            raise providers.ProviderError(str(exc)) from None
    key = service.api_key()
    if not key:
        raise providers.ProviderError("Save your Anthropic API key in Settings → Plugins → Ask Coldbook first.")
    return providers.Anthropic(key, stop_ev)


def answer(s: Session, question: str, conversation_id: int | None = None, view: str = "all",
           page: str | None = None, provider=None):
    question = (question or "").strip()[:QUESTION_MAX]
    run_id = uuid.uuid4().hex
    stop_ev = threading.Event()
    with _runs_lock:
        _runs[run_id] = stop_ev
    t0 = time.monotonic()
    model = service.model(s)
    conv = s.get(AssistantConversation, conversation_id) if conversation_id else None
    try:
        provider = provider or make_provider(s, stop_ev)
    except providers.ProviderError as e:
        yield {"type": "error", "message": str(e)}
        yield {"type": "done", "status": "error"}
        _forget(run_id)
        return
    if getattr(provider, "stop", None) is not None and provider.stop is not stop_ev:
        provider.stop = stop_ev  # tests hand in a provider; Stop still has to reach it
    if conv is None:
        conv = AssistantConversation(title=question[:80], provider=provider.name, model=model)
        s.add(conv)
        s.commit()
        s.refresh(conv)
    history = _history(s, conv.id)
    s.add(AssistantMessage(conversation_id=conv.id, role="user", text=question, view=view))
    conv.updated_at = utcnow()
    s.add(conv)
    s.commit()
    yield {"type": "start", "conversation_id": conv.id, "run_id": run_id, "title": conv.title}

    system = prompt.system(s, view, page)
    messages = history + [{"role": "user", "content": question}]
    ctx = {"view": view}
    sent = {"model": model, "system": [b["text"] for b in system], "earlier_messages": len(history),
            "question": question, "tool_results": []}
    steps: list[dict] = []
    text_parts: list[str] = []
    usage_sum = {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
    cost = 0.0
    status, error = "done", None
    calls = 0
    try:
        for req in range(MAX_REQUESTS):
            if service.over_cap(s) and provider.name != "replay":
                raise providers.ProviderError(
                    f"This month's cap of ${service.cap(s):,.2f} is reached. Raise it in Settings → Plugins → Ask "
                    "Coldbook, or wait for next month.")
            if time.monotonic() - t0 > MAX_SECONDS:
                raise providers.ProviderError("That took too long, so it was stopped. Try a narrower question.")
            last_round = calls >= MAX_TOOL_CALLS or req == MAX_REQUESTS - 1
            body = {"model": model, "max_tokens": MAX_TOKENS, "system": system, "tools": tools.schemas(),
                    "messages": messages, "output_config": {"effort": "medium"}}
            if last_round:
                body["tool_choice"] = {"type": "none"}
            msg = None
            for kind, val in provider.stream(body):
                if kind == "text":
                    text_parts.append(val)
                    yield {"type": "text", "text": val}
                elif kind == "message":
                    msg = val
            if msg is None:
                raise providers.ProviderError("Anthropic's answer couldn't be read. Try again.")
            u = msg.get("usage") or {}
            for k in usage_sum:
                usage_sum[k] += int(u.get(k) or 0)
            c = service.cost_of(model, u) if provider.name != "replay" else 0.0
            cost += c
            service.add_usage(s, c, int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0)
                              + int(u.get("cache_creation_input_tokens") or 0), int(u.get("output_tokens") or 0),
                              question=req == 0)
            content = msg.get("content") or []
            stop_reason = msg.get("stop_reason")
            uses = [b for b in content if b.get("type") == "tool_use"]
            if stop_reason == "refusal":
                raise providers.ProviderError("Claude declined to answer this one.")
            if stop_reason != "tool_use" or not uses or last_round:
                if stop_reason == "max_tokens":
                    text_parts.append("\n\n*(The answer was cut short.)*")
                    yield {"type": "text", "text": "\n\n*(The answer was cut short.)*"}
                break
            messages = messages + [{"role": "assistant", "content": content}]
            results = []
            for b in uses:
                if stop_ev.is_set():
                    raise providers.Stopped()
                calls += 1
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                if calls > MAX_TOOL_CALLS:
                    r = {"result": json.dumps({"error": "Tool call limit reached. Answer with what you have."}),
                         "summary": b.get("name", ""), "error": True, "ms": 0}
                else:
                    yield {"type": "tool", "name": b.get("name"), "summary": b.get("name")}
                    r = tools.run(s, b.get("name", ""), inp, ctx)
                steps.append({"tool": b.get("name"), "input": inp, "summary": r["summary"], "error": r["error"],
                              "ms": r["ms"]})
                sent["tool_results"].append({"tool": b.get("name"), "input": inp, "result": r["result"]})
                yield {"type": "tool_done", "name": b.get("name"), "summary": r["summary"], "error": r["error"],
                       "ms": r["ms"]}
                results.append({"type": "tool_result", "tool_use_id": b.get("id"), "content": r["result"],
                                **({"is_error": True} if r["error"] else {})})
            messages = messages + [{"role": "user", "content": results}]
            if text_parts and not "".join(text_parts).endswith("\n\n"):
                text_parts.append("\n\n")  # text written before a tool call stays, as its own paragraph
                yield {"type": "text", "text": "\n\n"}
    except providers.Stopped:
        status = "stopped"
    except providers.ProviderError as e:
        status, error = "error", str(e)
    except Exception as e:  # noqa: BLE001
        log.warning("Assistant answer failed: %s", type(e).__name__)
        status, error = "error", "Something went wrong while answering. Try again."
    finally:
        _forget(run_id)
    if error:
        yield {"type": "error", "message": error}
    text = "".join(text_parts).strip()
    m = AssistantMessage(conversation_id=conv.id, role="assistant", text=text, view=view, status=status,
                         steps=json.dumps(steps), sent=json.dumps(sent, ensure_ascii=False),
                         input_tokens=usage_sum["input_tokens"], output_tokens=usage_sum["output_tokens"],
                         cache_read_tokens=usage_sum["cache_read_input_tokens"],
                         cache_write_tokens=usage_sum["cache_creation_input_tokens"], cost_usd=round(cost, 6))
    s.add(m)
    conv.updated_at = utcnow()
    s.add(conv)
    s.commit()
    s.refresh(m)
    log.info("Assistant answer: %s, %d tool call(s), %d in / %d out tokens, $%.4f, %.1f s", status, calls,
             usage_sum["input_tokens"] + usage_sum["cache_read_input_tokens"] + usage_sum["cache_creation_input_tokens"],
             usage_sum["output_tokens"], cost, time.monotonic() - t0)
    yield {"type": "done", "status": status, "message_id": m.id, "cost_usd": round(cost, 4),
           "month_cost_usd": service.usage(s)["cost_usd"], "error": error}


def _forget(run_id: str) -> None:
    with _runs_lock:
        _runs.pop(run_id, None)
