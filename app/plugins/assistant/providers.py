"""Who answers: Anthropic's Messages API (streamed, with your key), or a scripted stand-in.

A provider's `stream(body)` yields ("text", piece) while the answer is written and ends with ("message", msg): the
whole assistant message as the Messages API returns it ({content: [...blocks], stop_reason, usage}). Thinking blocks
are kept with their signatures, since they must go back unchanged with the tool results.

The key goes only in a header; it is never logged and scrubbed from any error text.
"""
from __future__ import annotations

import json
import threading
import time

import httpx

from app.plugins.assistant import privacy

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2026-10-21"
TIMEOUT = httpx.Timeout(120.0, connect=10.0)
_transport: httpx.BaseTransport | None = None  # tests put a mock here
_sleep = time.sleep


class ProviderError(Exception):
    """Something to tell the person. Never holds the key."""


class Stopped(Exception):
    """The person pressed Stop."""


def _error_for(code: int, model: str) -> str:
    if code == 401:
        return "Anthropic didn't accept the API key. Check it, or save a new one in Settings → Plugins → Ask Coldbook."
    if code in (402, 403):
        return "Anthropic refused the request for this key (billing or permissions). Check your Anthropic Console."
    if code == 404:
        return f'Anthropic doesn\'t know the model "{model}" for this key. Change it in Settings → Plugins → Ask Coldbook.'
    if code == 413:
        return "This conversation has grown too long. Start a new chat."
    if code == 429:
        return "Anthropic says this key has reached its rate or spending limit. Wait a minute and try again."
    if code in (500, 502, 503, 504, 529):
        return "Anthropic is busy right now. Try again in a minute."
    return f"Anthropic couldn't handle the request (HTTP {code})."


class Anthropic:
    name = "anthropic"

    def __init__(self, key: str | None = None, stop: threading.Event | None = None, token: str | None = None):
        self.key = key      # an API key (x-api-key) ...
        self.token = token  # ... or a short-lived access token from the person's `ant auth login` (Bearer)
        self.stop = stop or threading.Event()

    def _headers(self) -> dict:
        auth = {"authorization": "Bearer " + self.token} if self.token else {"x-api-key": self.key or ""}
        return {**auth, "anthropic-version": API_VERSION, "content-type": "application/json",
                "accept": "text/event-stream"}

    def stream(self, body: dict):
        body = {**body, "stream": True}
        try:
            with httpx.Client(timeout=TIMEOUT, transport=_transport) as c:
                for attempt in (1, 2):
                    with c.stream("POST", API_URL, headers=self._headers(), json=body) as r:
                        if r.status_code in (500, 503, 529) and attempt == 1:
                            r.read()
                            _sleep(2.0)
                            continue
                        if r.status_code >= 400:
                            r.read()
                            if r.status_code == 401 and self.token:
                                from app.plugins.assistant import service

                                service.forget_ant_token()
                                raise ProviderError("Anthropic didn't accept your sign-in. It may have expired: sign "
                                                    "in again in Settings → Plugins → Ask Coldbook (or run ant auth "
                                                    "login in a terminal), then ask again.")
                            raise ProviderError(_error_for(r.status_code, body.get("model", "")))
                        yield from self._events(r)
                        return
        except httpx.TimeoutException:
            raise ProviderError("Anthropic took too long to answer. Try again, or ask a narrower question.") from None
        except (httpx.HTTPError, OSError):
            # No detail from the exception: it can carry request data.
            raise ProviderError("Coldbook couldn't reach api.anthropic.com. Check the internet connection, and that a "
                                "firewall or VPN isn't blocking it.") from None

    def _events(self, r: httpx.Response):
        msg: dict = {"content": [], "stop_reason": None, "usage": {}}
        blocks: dict[int, dict] = {}
        partial: dict[int, list[str]] = {}
        event = None
        for line in r.iter_lines():
            if self.stop.is_set():
                raise Stopped()
            if line.startswith("event:"):
                event = line[6:].strip()
                continue
            if not line.startswith("data:"):
                continue
            try:
                data = json.loads(line[5:].strip())
            except ValueError:
                continue
            kind = data.get("type") or event
            if kind == "message_start":
                m = data.get("message") or {}
                msg["usage"] = dict(m.get("usage") or {})
                msg["model"] = m.get("model")
            elif kind == "content_block_start":
                i = data.get("index", len(blocks))
                blocks[i] = dict(data.get("content_block") or {})
                if blocks[i].get("type") in ("tool_use", "server_tool_use"):
                    blocks[i]["input"] = {}
                    partial[i] = []
            elif kind == "content_block_delta":
                i, d = data.get("index", 0), data.get("delta") or {}
                b = blocks.setdefault(i, {"type": "text", "text": ""})
                t = d.get("type")
                if t == "text_delta":
                    b["text"] = b.get("text", "") + d.get("text", "")
                    yield ("text", d.get("text", ""))
                elif t == "input_json_delta":
                    partial.setdefault(i, []).append(d.get("partial_json", ""))
                elif t == "thinking_delta":
                    b["thinking"] = b.get("thinking", "") + d.get("thinking", "")
                elif t == "signature_delta":
                    b["signature"] = d.get("signature", "")
                elif t == "citations_delta":
                    b.setdefault("citations", []).append(d.get("citation"))
            elif kind == "content_block_stop":
                i = data.get("index", 0)
                if i in partial:
                    raw = "".join(partial.pop(i))
                    try:
                        blocks[i]["input"] = json.loads(raw) if raw.strip() else {}
                    except ValueError:
                        blocks[i]["input"] = {}
            elif kind == "message_delta":
                d = data.get("delta") or {}
                if d.get("stop_reason"):
                    msg["stop_reason"] = d["stop_reason"]
                msg["usage"].update(data.get("usage") or {})  # cumulative counts
            elif kind == "error":
                err = (data.get("error") or {}).get("type", "")
                raise ProviderError("Anthropic is busy right now. Try again in a minute." if err == "overloaded_error"
                                    else "Anthropic stopped the answer with an error. Try again.")
            elif kind == "message_stop":
                break
        msg["content"] = [blocks[i] for i in sorted(blocks)]
        yield ("message", msg)


# ---------------------------------------------------------------------------
# Scripted stand-ins: tests, and demo mode (where the network is closed)
# ---------------------------------------------------------------------------


class Scripted:
    """Plays back a list of assistant messages, one per request. Tests use it; it records every request body."""

    name = "replay"

    def __init__(self, messages: list[dict], stop: threading.Event | None = None):
        self.messages = list(messages)
        self.bodies: list[dict] = []
        self.stop = stop or threading.Event()

    def stream(self, body: dict):
        self.bodies.append(json.loads(json.dumps(body)))
        msg = self.messages.pop(0) if self.messages else {"content": [{"type": "text", "text": "Done."}],
                                                          "stop_reason": "end_turn", "usage": {}}
        for b in msg.get("content", []):
            if b.get("type") == "text":
                for word in b["text"].split(" "):
                    if self.stop.is_set():
                        raise Stopped()
                    yield ("text", word + " ")
                break
        yield ("message", msg)


_DEMO_ROUTES = [
    (("spend", "spent", "expense", "categor", "payee", "income", "saving"), "get_spending", {"period": "last_month"}),
    (("budget",), "get_budgets", {}),
    (("tax", "gain", "8949", "basis", "lot"), "get_lots", {}),
    (("bitcoin", "btc", "crypto", "eth", "coin", "sol", "xrp", "ltc"), "get_crypto_holdings", {}),
    (("perform", "change", "grow", "drop", "month", "year", "week"), "get_performance", {"period": "1M"}),
    (("transaction", "bought", "paid", "purchase"), "search_transactions", {"limit": 10}),
    (("account",), "list_accounts", {}),
]


class Demo:
    """Demo mode: no model at all. Picks one tool from the question's words, runs it, and shows its key figures,
    clearly labeled as scripted. Lets the panel be tried, and screenshotted, on the sample data without a key."""

    name = "replay"

    def __init__(self, stop: threading.Event | None = None):
        self.stop = stop or threading.Event()
        self.n = 0

    def stream(self, body: dict):
        self.n += 1
        last = body["messages"][-1]
        if self.n == 1:
            q = last["content"] if isinstance(last["content"], str) else ""
            ql = q.lower()
            name, inp = next(((n, i) for words, n, i in _DEMO_ROUTES if any(w in ql for w in words)),
                             ("get_overview", {}))
            yield ("message", {"content": [{"type": "tool_use", "id": "demo_1", "name": name, "input": inp}],
                               "stop_reason": "tool_use", "usage": {}})
            return
        result, tool = {}, ""
        for b in last.get("content", []) if isinstance(last.get("content"), list) else []:
            if b.get("type") == "tool_result":
                try:
                    result = json.loads(b.get("content") or "{}")
                except ValueError:
                    result = {}
        for m in body["messages"]:
            for b in m.get("content") if isinstance(m.get("content"), list) else []:
                if b.get("type") == "tool_use":
                    tool = b.get("name", "")
        lines = ["*Demo mode: this answer is scripted from the sample data, not written by a model. With your own "
                 "data and an Anthropic key, Claude answers in its own words.*", "", "| | |", "|---|---:|"]
        for k, v in _demo_rows(tool, result)[:12]:
            lines.append(f"| {k} | {v} |")
        text = "\n".join(lines)
        for piece in text.split(" "):
            if self.stop.is_set():
                raise Stopped()
            yield ("text", piece + " ")
        yield ("message", {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "usage": {}})


def _usd(v) -> str:
    return "—" if v is None else (f"-${-v:,.0f}" if v < 0 else f"${v:,.0f}")


def _pct(v) -> str:
    return "—" if v is None else f"{v:+.1f}%"


def _demo_rows(tool: str, r: dict) -> list[tuple[str, str]]:
    """The few figures a person would want first from each tool's result."""
    rows: list[tuple[str, str]] = []
    if tool == "get_overview":
        rows += [("Net worth", _usd(r.get("net_worth_usd"))), ("Assets", _usd(r.get("assets_usd"))),
                 ("Debts", _usd(-(r.get("liabilities_usd") or 0)))]
        rows += [(c["category"], _usd(c["usd"])) for c in r.get("by_category", [])]
    elif tool == "get_spending":
        h = r.get("headline") or {}
        for k, label in (("income", "Income"), ("spending", "Spending"), ("net", "Net")):
            x = h.get(k) or {}
            rows.append((label, f"{_usd(x.get('value'))} ({_pct(x.get('change_pct'))} vs before)"))
        rows += [(c["name"], _usd(c.get("amount"))) for c in r.get("spending_by_category", [])[:6]]
    elif tool == "get_performance":
        d = r.get("selected") or {}
        rows.append((f"Change, {(d.get('label') or '').lower()}", f"{_usd(d.get('change_usd'))} ({_pct(d.get('change_pct'))})"))
        rows += [("Gainer: " + str(g.get("label")), _usd(g.get("change_usd"))) for g in d.get("gainers", [])[:3]]
        rows += [("Loser: " + str(g.get("label")), _usd(g.get("change_usd"))) for g in d.get("losers", [])[:3]]
    elif tool == "get_crypto_holdings":
        rows.append(("Crypto total", _usd(r.get("total_usd"))))
        rows += [(f"{a['asset']} ({a.get('quantity'):,.4f})", _usd(a.get("value_usd"))) for a in r.get("assets", [])]
    elif tool == "get_budgets":
        t = r.get("totals") or {}
        rows += [("Budgeted", _usd(t.get("budget"))), ("Spent", _usd(t.get("spent"))), ("Left", _usd(t.get("left")))]
        rows += [(b["name"] + " (" + str(b.get("pace")) + ")", f"{_usd(b.get('spent'))} of {_usd(b.get('budget'))}")
                 for b in r.get("budgets", [])[:6]]
    elif tool == "get_lots":
        rows += [(b["asset"], f"value {_usd(b.get('value'))}, gain {_usd((b.get('st_gain') or 0) + (b.get('lt_gain') or 0))}")
                 for b in r.get("by_asset", [])]
        rows.append(("Lots turning long term within 90 days", str(r.get("turning_long_term_within_90_days"))))
    elif tool == "search_transactions":
        rows += [(f"{t.get('date')} {t.get('payee')}", _usd(t.get("amount"))) for t in r.get("transactions", [])[:10]]
    elif tool == "list_accounts":
        rows += [(str(a.get("name")), _usd(a.get("value_usd"))) for a in r.get("accounts", [])[:10]]
    return rows or [("Result", "see What was sent")]


def scrub(text: str, key: str | None) -> str:
    text = text.replace(key, "[key]") if key else text
    return privacy.scrub_text(text)
