"""Ask Coldbook (app/plugins/assistant): the privacy scrub, every tool on the sample data, the answer loop with a
scripted model, Anthropic's streamed answers, the limits, and the endpoints' guards."""
import json
import threading
from datetime import date

import httpx
import pytest
from sqlmodel import Session, create_engine, select

from app import db, demo_data, plugins
from app.models import AssistantConversation, AssistantMessage, Setting
from app.plugins.assistant import loop, privacy, providers, service, tools
from tests.test_assets import H, client  # noqa: F401  (shared app fixture)

XPUB = "xpub6CatWdiZiodmUeTDp8LT5or8nmbKNcuyvz7WyksVFkKB4RHwCD3XyuvPEbvqAQY3rAPshWcMLoP2fMFMKHPJ4ZeZXYVUhLv1VMrjPC7PW6V"
BECH32 = "bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu"
ETH = "0x4caec639612f509a819676a1d67b7a7a7e793ef4"
TXID = "a1075db55d416d3ca199f55b6084e2115b9345e16c5cf302fc80e9d5fbf5d48d"


# ---------------------------------------------------------------------------
# Privacy
# ---------------------------------------------------------------------------


def test_scrub_hides_keys_addresses_and_hashes():
    text = (f"xpub {XPUB} paid to {BECH32} and {ETH}, tx {TXID}, legacy 1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2, "
            "xrp rHb9CJAWyB4rj91VRWn96DkukG4bwdtyTh, sol 7EcDhSYGxXyscszYEp35KHN8vvw3svAuLKTzXwCFLtV, "
            "key sk-ant-api03-abcdefghijklmnop")
    out = privacy.scrub_text(text)
    for secret in (XPUB, BECH32, ETH, TXID, "1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2", "rHb9CJAWyB4rj91VRWn96DkukG4bwdtyTh",
                   "7EcDhSYGxXyscszYEp35KHN8vvw3svAuLKTzXwCFLtV", "sk-ant-api03"):
        assert secret not in out
    assert out.count(privacy.HIDDEN) >= 8
    # ordinary words, amounts and dates pass
    plain = "Groceries at MAPLE STREET GROCER, -66.20 on 2026-11-05 (Acme LLC 50%), BTC 1.03978998"
    assert privacy.scrub_text(plain) == plain


def test_clean_drops_private_fields_and_keeps_amounts():
    data = {"name": "Acme Treasury", "first_address": BECH32, "address": "1420 Maple Grove Ln",
            "accounts": [{"label": "Savings", "xpub": XPUB, "tx_hash": TXID, "amount": 1.03978998, "color": "#fff"}],
            "note": f"sent to {BECH32}", "value": float("nan")}
    out = privacy.clean(data)
    assert "first_address" not in out and "address" not in out
    assert out["accounts"][0] == {"label": "Savings", "amount": 1.03978998}
    assert out["note"] == "sent to [hidden]" and out["value"] is None
    assert not privacy.leaks(json.dumps(out))


# ---------------------------------------------------------------------------
# Tools on the sample database
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def sample_db(tmp_path_factory):
    path = tmp_path_factory.mktemp("assistant") / "demo.db"
    demo_data.build(path, seed=7, as_of=date(2026, 12, 1))
    return path


@pytest.fixture()
def sample_copy(sample_db, tmp_path):
    import shutil

    return shutil.copy(sample_db, tmp_path / "demo.db")


@pytest.fixture()
def sample(sample_copy, monkeypatch):
    eng = create_engine(f"sqlite:///{sample_copy}")
    monkeypatch.setattr(db, "_engine", eng)
    monkeypatch.setattr("app.api.routes._prices.current", lambda: dict(demo_data.PRICES_NOW))
    monkeypatch.setattr("app.api.routes._prices.usd_of", lambda c: demo_data.PRICES_NOW.get(c, 1.0))
    with Session(eng) as s:
        yield s


CALLS = [
    ("get_overview", {}), ("get_overview", {"view": "mine"}), ("list_accounts", {}), ("list_accounts", {"category": "cash"}),
    ("get_crypto_holdings", {}), ("get_crypto_holdings", {"asset": "BTC", "view": "mine"}),
    ("get_history", {"start": "2026-06-01", "end": "2026-12-01"}), ("get_history", {"group": "category"}),
    ("get_history", {"group": "items", "start": "2026-11-01", "end": "2026-12-01"}),
    ("get_performance", {}), ("get_performance", {"period": "YTD", "view": "ent:b1"}),
    ("get_spending", {"period": "last_month"}), ("get_spending", {"period": "last_quarter", "categories": ["Food"]}),
    ("get_spending", {"period": "custom", "start": "2026-01-01", "end": "2026-06-30", "compare": "year_ago"}),
    ("search_transactions", {"text": "grocer", "limit": 5}), ("search_transactions", {"min_amount": 500}),
    ("get_budgets", {"month": "2026-11"}), ("get_tax_summary", {"year": 2025}), ("get_tax_summary", {"year": 2026, "owner": "Acme LLC"}),
    ("get_lots", {}), ("get_lots", {"show": "all", "asset": "BTC"}), ("get_lots", {"show": "turning_long_soon"}),
]


@pytest.mark.parametrize("name,inp", CALLS)
def test_every_tool_answers_on_the_sample_without_leaking(sample, name, inp):
    r = tools.run(sample, name, inp, {"view": "all"})
    assert not r["error"], r["result"]
    data = json.loads(r["result"])
    assert data and r["summary"]
    assert not privacy.leaks(r["result"]), privacy.leaks(r["result"])[:3]
    assert len(r["result"]) < 60_000  # results stay small enough to send


def test_tool_figures_are_the_pages_figures(sample):
    from app.api.networth import networth
    from app.services import spending

    nw = networth(sample, "mine")
    got = json.loads(tools.run(sample, "get_overview", {"view": "mine"}, {})["result"])
    assert got["net_worth_usd"] == pytest.approx(nw["net_worth_usd"])
    rep = spending.report(sample, "all", "last_month")
    got = json.loads(tools.run(sample, "get_spending", {"period": "last_month"}, {})["result"])
    assert got["headline"]["spending"]["value"] == pytest.approx(rep["headline"]["spending"]["value"])


def test_bad_tool_input_comes_back_as_an_error_the_model_can_fix(sample):
    r = tools.run(sample, "get_spending", {"period": "fortnight"}, {})
    assert r["error"] and "period is one of" in json.loads(r["result"])["error"]
    r = tools.run(sample, "search_transactions", {"categories": ["Yachts"]}, {})
    assert r["error"] and "No category" in json.loads(r["result"])["error"]
    r = tools.run(sample, "no_such_tool", {}, {})
    assert r["error"]
    r = tools.run(sample, "get_overview", {"view": "everyone's"}, {})
    assert r["error"]


def test_tools_are_read_only(sample, sample_copy):
    from pathlib import Path

    before = Path(sample_copy).read_bytes()
    for name, inp in CALLS:
        tools.run(sample, name, inp, {"view": "all"})
    sample.rollback()
    assert Path(sample_copy).read_bytes() == before


# ---------------------------------------------------------------------------
# The answer loop, with a scripted model
# ---------------------------------------------------------------------------


def _tool_msg(name, inp=None, i=1, usage=None):
    return {"content": [{"type": "thinking", "thinking": "", "signature": "sig"},
                        {"type": "tool_use", "id": f"tu_{i}", "name": name, "input": inp or {}}],
            "stop_reason": "tool_use", "usage": usage or {"input_tokens": 1000, "output_tokens": 50}}


def _text_msg(text, usage=None):
    return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn",
            "usage": usage or {"input_tokens": 200, "cache_read_input_tokens": 3000, "output_tokens": 100}}


class Priced(providers.Scripted):
    name = "anthropic"  # priced like a real answer


def _run(s, provider, question="How much is my net worth?", **kw):
    return list(loop.answer(s, question, provider=provider, **kw))


def test_an_answer_runs_tools_streams_text_and_keeps_what_was_sent(sample):
    p = Priced([_tool_msg("get_overview"), _text_msg("Your net worth is **$1.56M**.")])
    evs = _run(sample, p)
    kinds = [e["type"] for e in evs]
    assert kinds[0] == "start" and kinds[-1] == "done" and "tool" in kinds and "tool_done" in kinds
    text = "".join(e["text"] for e in evs if e["type"] == "text")
    assert "$1.56M" in text
    done = evs[-1]
    assert done["status"] == "done" and done["cost_usd"] > 0
    # the second request carried the thinking block back unchanged, then the tool result
    second = p.bodies[1]["messages"]
    assert second[-2]["role"] == "assistant" and second[-2]["content"][0]["signature"] == "sig"
    result = second[-1]["content"][0]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "tu_1"
    assert "net_worth_usd" in result["content"]
    # the static system prompt is cached, the tools are sent, every figure must come from them
    assert p.bodies[0]["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert {t["name"] for t in p.bodies[0]["tools"]} == set(tools.TOOLS)
    m = sample.get(AssistantMessage, done["message_id"])
    sent = json.loads(m.sent)
    assert sent["question"] == "How much is my net worth?" and sent["tool_results"][0]["tool"] == "get_overview"
    assert sent["tool_results"][0]["result"] == result["content"]
    assert json.loads(m.steps)[0]["summary"].startswith("Net worth overview")
    assert service.usage(sample)["questions"] == 1 and service.usage(sample)["cost_usd"] > 0
    # cost: Opus 5.5 prices on both requests
    expect = (1000 * 4 + 50 * 20 + 200 * 4 + 3000 * 0.2 + 100 * 20) / 1e6
    assert m.cost_usd == pytest.approx(expect)


def test_a_follow_up_sends_the_earlier_questions_and_answers_only(sample):
    p1 = Priced([_tool_msg("get_overview"), _text_msg("It is $1.56M.")])
    cid = _run(sample, p1)[0]["conversation_id"]
    p2 = Priced([_text_msg("Crypto is 7.5% of it.")])
    _run(sample, p2, "And what share is crypto?", conversation_id=cid)
    msgs = p2.bodies[0]["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert msgs[1]["content"] == "It is $1.56M." and msgs[2]["content"] == "And what share is crypto?"
    assert len(sample.exec(select(AssistantMessage).where(AssistantMessage.conversation_id == cid)).all()) == 4


def test_tool_calls_are_capped_and_the_last_round_cannot_call_tools(sample):
    p = Priced([_tool_msg("get_overview", i=i) for i in range(20)])
    evs = _run(sample, p)
    assert sum(1 for e in evs if e["type"] == "tool") == loop.MAX_TOOL_CALLS
    assert p.bodies[-1].get("tool_choice") == {"type": "none"}
    assert evs[-1]["status"] == "done"
    assert len(p.bodies) <= loop.MAX_REQUESTS


def test_the_monthly_cap_stops_asking(sample):
    service.set_cap(sample, 1.0)
    service.add_usage(sample, 1.5, 0, 0)
    evs = _run(sample, Priced([_text_msg("never")]))
    assert any(e["type"] == "error" and "cap" in e["message"] for e in evs)
    assert evs[-1]["status"] == "error"


def test_stop_ends_the_answer_and_keeps_it_as_stopped(sample):
    p = Priced([_text_msg(" ".join(["word"] * 200))])
    gen = loop.answer(sample, "Tell me everything", provider=p)
    start = next(gen)
    next(gen)  # the first words
    assert loop.stop(start["run_id"])
    rest = list(gen)
    assert rest[-1]["status"] == "stopped"
    assert sample.get(AssistantMessage, rest[-1]["message_id"]).status == "stopped"
    assert not loop.stop(start["run_id"])  # forgotten once done


def test_old_conversations_are_swept(sample):
    from datetime import datetime, timedelta, timezone

    cid = _run(sample, Priced([_text_msg("hi")]))[0]["conversation_id"]
    c = sample.get(AssistantConversation, cid)
    c.updated_at = datetime.now(timezone.utc) - timedelta(days=100)
    sample.add(c)
    sample.commit()
    assert service.sweep(sample) >= 1
    assert sample.get(AssistantConversation, cid) is None
    assert not sample.exec(select(AssistantMessage).where(AssistantMessage.conversation_id == cid)).all()


def test_demo_mode_answers_with_a_script(sample):
    evs = _run(sample, providers.Demo(), "What did I spend last month?")
    assert any(e["type"] == "tool_done" and e["name"] == "get_spending" for e in evs)
    text = "".join(e["text"] for e in evs if e["type"] == "text")
    assert "Demo mode" in text and "|" in text
    assert evs[-1]["status"] == "done" and evs[-1]["cost_usd"] == 0


# ---------------------------------------------------------------------------
# Anthropic's streamed answer
# ---------------------------------------------------------------------------


def _sse(events):
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


STREAM = [
    {"type": "message_start", "message": {"model": "claude-opus-5-5", "usage": {"input_tokens": 120, "cache_read_input_tokens": 2900, "output_tokens": 1}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "EqQBCgIYAhIM"}},
    {"type": "content_block_stop", "index": 0},
    {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Let me "}},
    {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "check."}},
    {"type": "content_block_stop", "index": 1},
    {"type": "content_block_start", "index": 2, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "get_spending", "input": {}}},
    {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": "{\"period\": \"last_"}},
    {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": "month\"}"}},
    {"type": "content_block_stop", "index": 2},
    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 61}},
    {"type": "message_stop"},
]


def test_anthropic_stream_is_rebuilt_into_a_message(monkeypatch):
    seen = {}

    def handler(req):
        seen["headers"], seen["body"] = req.headers, json.loads(req.content)
        return httpx.Response(200, content=_sse(STREAM), headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(providers, "_transport", httpx.MockTransport(handler))
    out = list(providers.Anthropic("sk-ant-test-key-0123456789").stream({"model": "claude-opus-5-5", "messages": []}))
    assert [v for k, v in out if k == "text"] == ["Let me ", "check."]
    msg = out[-1][1]
    assert msg["stop_reason"] == "tool_use"
    assert msg["content"][0] == {"type": "thinking", "thinking": "", "signature": "EqQBCgIYAhIM"}
    assert msg["content"][2]["input"] == {"period": "last_month"}
    assert msg["usage"]["output_tokens"] == 61 and msg["usage"]["cache_read_input_tokens"] == 2900
    assert seen["body"]["stream"] is True and seen["headers"]["x-api-key"] == "sk-ant-test-key-0123456789"
    assert seen["headers"]["anthropic-version"] == providers.API_VERSION


@pytest.mark.parametrize("code,words", [(401, "didn't accept"), (404, "doesn't know the model"), (429, "limit"), (529, "busy")])
def test_anthropic_errors_say_what_to_do_and_never_hold_the_key(monkeypatch, code, words):
    monkeypatch.setattr(providers, "_sleep", lambda s: None)
    monkeypatch.setattr(providers, "_transport", httpx.MockTransport(
        lambda req: httpx.Response(code, json={"error": {"message": "key sk-ant-secret-0123456789 bad"}})))
    with pytest.raises(providers.ProviderError) as e:
        list(providers.Anthropic("sk-ant-secret-0123456789").stream({"model": "claude-opus-5-5", "messages": []}))
    assert words in str(e.value) and "sk-ant" not in str(e.value)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


def _on(client):  # noqa: F811
    r = client.put("/api/plugins/assistant", json={"enabled": True, "acknowledged": True}, headers=H)
    assert r.status_code == 200, r.text


def test_everything_refuses_while_the_plugin_is_off(client):  # noqa: F811
    assert client.get("/api/assistant/status").json()["plugin_on"] is False
    r = client.post("/api/assistant/chat", json={"question": "hi"}, headers=H)
    assert r.status_code == 403 and "Ask Coldbook is off" in r.json()["detail"]
    assert client.get("/api/assistant/conversations").status_code == 403
    assert client.put("/api/plugins/assistant", json={"enabled": True}, headers=H).status_code == 400  # warning not accepted
    assert "ask-fab" not in client.get("/").text


def test_key_is_write_only_and_checked(client, fake_keychain):  # noqa: F811
    _on(client)
    r = client.put("/api/settings/assistant", json={"api_key": "not-a-key"}, headers=H)
    assert r.status_code == 422
    r = client.put("/api/settings/assistant", json={"api_key": "sk-ant-api03-" + "x" * 40, "cap_usd": 15, "keep_days": 30,
                                                     "model": "claude-sonnet-5-5"}, headers=H)
    assert r.status_code == 200
    body = r.json()
    assert body["key_saved"] and body["cap_usd"] == 15 and body["keep_days"] == 30 and body["model"] == "claude-sonnet-5-5"
    assert "sk-ant" not in r.text
    assert fake_keychain.items[service.KEY_ITEM].startswith("sk-ant-api03-")
    assert client.put("/api/settings/assistant", json={"keep_days": 45}, headers=H).status_code == 422
    assert client.put("/api/settings/assistant", json={"model": "gpt-5.5"}, headers=H).status_code == 422
    assert client.delete("/api/settings/assistant/key", headers=H).json()["key_saved"] is False


def test_chat_streams_events_and_lists_the_conversation(client, monkeypatch, fake_keychain):  # noqa: F811
    _on(client)
    fake_keychain.items[service.KEY_ITEM] = "sk-ant-api03-" + "y" * 40
    answers = [STREAM, [
        {"type": "message_start", "message": {"usage": {"input_tokens": 300, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "You spent nothing."}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 9}},
        {"type": "message_stop"}]]
    monkeypatch.setattr(providers, "_transport", httpx.MockTransport(
        lambda req: httpx.Response(200, content=_sse(answers.pop(0)), headers={"content-type": "text/event-stream"})))
    r = client.post("/api/assistant/chat", json={"question": "What did I spend last month?", "view": "mine", "page": "/spending"},
                    headers=H)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    evs = [json.loads(line[6:]) for line in r.text.split("\n") if line.startswith("data: ")]
    assert [e["type"] for e in evs][0] == "start" and evs[-1]["type"] == "done" and evs[-1]["status"] == "done"
    assert "You spent nothing." in "".join(e["text"] for e in evs if e["type"] == "text")
    convs = client.get("/api/assistant/conversations").json()["conversations"]
    assert convs[0]["title"] == "What did I spend last month?"
    detail = client.get(f"/api/assistant/conversations/{convs[0]['id']}").json()
    assert [m["role"] for m in detail["messages"]] == ["user", "assistant"]
    mid = detail["messages"][1]["id"]
    sent = client.get(f"/api/assistant/messages/{mid}/sent").json()
    assert sent["tool_results"][0]["tool"] == "get_spending" and "spending.html" not in json.dumps(sent)
    assert "mine" in sent["system"][1] and "Spending" in sent["system"][1]
    assert "sk-ant" not in json.dumps(sent)
    assert client.delete(f"/api/assistant/conversations/{convs[0]['id']}", headers=H).status_code == 200
    assert client.get("/api/assistant/conversations").json()["conversations"] == []


def test_chat_without_a_key_says_how_to_add_one(client):  # noqa: F811
    _on(client)
    r = client.post("/api/assistant/chat", json={"question": "hi"}, headers=H)
    evs = [json.loads(line[6:]) for line in r.text.split("\n") if line.startswith("data: ")]
    assert evs[0]["type"] == "error" and "API key" in evs[0]["message"]


def test_pages_show_the_ask_button_only_when_on(client):  # noqa: F811
    _on(client)
    for page in ("/", "/accounts", "/real-estate", "/spending", "/performance", "/tax"):
        html = client.get(page).text
        assert 'class="ask-fab"' in html and "/static/js/assistant.js" in html, page


def test_phones_are_refused_unless_allowed(client, monkeypatch):  # noqa: F811
    from app.plugins.assistant import api

    _on(client)
    monkeypatch.setattr(api, "_remote", lambda request: True)
    r = client.post("/api/assistant/chat", json={"question": "hi"}, headers=H)
    assert r.status_code == 403 and "computer Coldbook runs on" in r.json()["detail"]
    with Session(db.get_engine()) as s:
        service.set_phone(s, True)
    assert client.get("/api/assistant/conversations").status_code == 200
    # the key can't be changed from a phone even then
    assert client.put("/api/settings/assistant", json={"api_key": "sk-ant-api03-" + "z" * 40}, headers=H).status_code == 403


# ---------------------------------------------------------------------------
# The ant sign-in instead of a key
# ---------------------------------------------------------------------------


class _Ran:
    def __init__(self, out="tok-abc.def_123", code=0):
        self.stdout, self.stderr, self.returncode = out, "account jane@example.com", code


def _fake_ant(monkeypatch, out="tok-abc.def_123", code=0, calls=None):
    calls = calls if calls is not None else []

    def run(args, **kw):
        calls.append((args, kw.get("env") or {}))
        return _Ran(out, code)

    monkeypatch.setattr(service, "_find_ant", lambda: ("/usr/local/bin/ant", False))
    monkeypatch.setattr(service.subprocess, "run", run)
    service.forget_ant_token()
    return calls


def test_ant_token_is_asked_for_cached_and_never_needs_a_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-be-passed-000000")
    calls = _fake_ant(monkeypatch)
    assert service.ant_token() == "tok-abc.def_123"
    assert service.ant_token() == "tok-abc.def_123"
    assert len(calls) == 1  # reused from memory
    args, env = calls[0]
    assert args[1:] == ["auth", "print-credentials", "--access-token"]
    assert "ANTHROPIC_API_KEY" not in env  # a key in the environment would shadow the sign-in
    service.ant_token(fresh=True)
    assert len(calls) == 2
    service.forget_ant_token()


@pytest.mark.parametrize("out,code", [("", 1), ('{"access_token": "x"}', 0), ("two words", 0)])
def test_ant_not_signed_in_says_how_and_shows_no_output(monkeypatch, out, code):
    _fake_ant(monkeypatch, out, code)
    with pytest.raises(service.AntError) as e:
        service.ant_token()
    assert "ant auth login" in str(e.value) and "jane" not in str(e.value)


def test_ant_missing_says_how_to_install(monkeypatch):
    monkeypatch.setattr(service, "_find_ant", lambda: (None, False))
    service.forget_ant_token()
    with pytest.raises(service.AntError) as e:
        service.ant_token()
    assert "couldn't find the ant command" in str(e.value)


def test_token_goes_as_bearer_and_401_forgets_it(monkeypatch):
    seen = {}

    def handler(req):
        seen["h"] = req.headers
        return httpx.Response(401, json={})

    monkeypatch.setattr(providers, "_transport", httpx.MockTransport(handler))
    _fake_ant(monkeypatch)
    service.ant_token()
    with pytest.raises(providers.ProviderError) as e:
        list(providers.Anthropic(token="tok-abc.def_123").stream({"model": "claude-opus-5-5", "messages": []}))
    assert seen["h"]["authorization"] == "Bearer tok-abc.def_123" and "x-api-key" not in seen["h"]
    assert "ant auth login" in str(e.value) and "tok-" not in str(e.value)
    assert service._ant_cache["token"] is None


def test_choosing_ant_sign_in_then_chatting_with_it(client, monkeypatch):  # noqa: F811
    _on(client)
    _fake_ant(monkeypatch)
    r = client.put("/api/settings/assistant", json={"auth": "ant"}, headers=H)
    assert r.status_code == 200 and r.json()["auth"] == "ant" and r.json()["ready"] is True
    assert client.put("/api/settings/assistant", json={"auth": "other"}, headers=H).status_code == 422
    chk = client.post("/api/assistant/ant-check", headers=H).json()
    assert chk == {"ok": True, "error": None} and "tok-" not in json.dumps(chk)
    seen = {}

    def handler(req):
        seen["auth"] = req.headers.get("authorization")
        return httpx.Response(200, content=_sse([
            {"type": "message_start", "message": {"usage": {"input_tokens": 10, "output_tokens": 1}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hi."}},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 2}},
            {"type": "message_stop"}]), headers={"content-type": "text/event-stream"})

    monkeypatch.setattr(providers, "_transport", httpx.MockTransport(handler))
    r = client.post("/api/assistant/chat", json={"question": "hi"}, headers=H)
    assert '"done"' in r.text and seen["auth"] == "Bearer tok-abc.def_123"
    assert "tok-abc" not in r.text
    assert client.put("/api/settings/assistant", json={"auth": "key"}, headers=H).json()["auth"] == "key"
    service.forget_ant_token()


def test_apache_ant_is_skipped_and_named(monkeypatch, tmp_path):
    apache = tmp_path / "brew" / "ant"
    apache.parent.mkdir()
    apache.write_text('#!/bin/sh\nANT_HOME=/opt/homebrew/Cellar/ant/1.10.15/libexec\nexec java ...\n')
    apache.chmod(0o755)
    real = tmp_path / "local" / "ant"
    real.parent.mkdir()
    real.write_bytes(b"\x7fELF anthropic cli")
    real.chmod(0o755)
    monkeypatch.setattr(service, "_ant_candidates", lambda: [apache, real])
    assert service._find_ant() == (str(real), False)
    monkeypatch.setattr(service, "_ant_candidates", lambda: [apache])
    assert service._find_ant() == (None, True)
    service.forget_ant_token()
    with pytest.raises(service.AntError) as e:
        service.ant_token()
    assert "Apache Ant" in str(e.value) and "brew uninstall ant" in str(e.value)


def test_apache_ant_output_is_recognised(monkeypatch):
    _fake_ant(monkeypatch, "Buildfile: build.xml does not exist!\nBuild failed", 1)
    with pytest.raises(service.AntError) as e:
        service.ant_token()
    assert "Apache Ant" in str(e.value)


# ---------------------------------------------------------------------------
# One-click setup: install ant, sign in through the browser (antsetup.py)
# ---------------------------------------------------------------------------

from app.plugins.assistant import antsetup  # noqa: E402

AUTH_URL = ("https://platform.claude.com/oauth/authorize?client_id=x&code_challenge=c&code_challenge_method=S256"
            "&redirect_uri=http%3A%2F%2Flocalhost%3A40123%2Fcallback&response_type=code&scope=user%3Ainference&state=s")


@pytest.fixture
def setup_reset():
    antsetup.reset()
    yield
    antsetup.reset()


def _wait(pred, secs=5.0):
    import time

    end = time.monotonic() + secs
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def test_only_the_consoles_own_page_coming_back_here_is_opened():
    assert antsetup._safe_url(AUTH_URL)
    assert not antsetup._safe_url(AUTH_URL.replace("platform.claude.com", "platform.claude.com.evil.example"))
    assert not antsetup._safe_url(AUTH_URL.replace("https://", "http://"))
    assert not antsetup._safe_url(AUTH_URL.replace("localhost", "evil.example"))
    assert not antsetup._safe_url("https://platform.claude.com/somewhere-else?redirect_uri=http://localhost:1/")


class _Proc:
    """A fake `ant auth login`: prints the URL like ant does, then waits until released."""

    def __init__(self, lines, code=0):
        self._lines, self.code, self.done, self.killed = lines, code, threading.Event(), False
        self.stdout = iter(self._gen())

    def _gen(self):
        yield from self._lines
        self.done.wait(5)

    def wait(self):
        self.done.wait(5)
        return -9 if self.killed else self.code

    def poll(self):
        return None if not self.done.is_set() else self.code

    def kill(self):
        self.killed = True
        self.done.set()


def _fake_login(monkeypatch, proc, calls):
    monkeypatch.setattr(service, "_find_ant", lambda: ("/opt/homebrew/bin/ant", False))

    def popen(args, **kw):
        calls.append((args, kw))
        return proc

    monkeypatch.setattr(antsetup.subprocess, "Popen", popen)


def test_sign_in_hands_the_page_to_the_browser_then_finishes(monkeypatch, setup_reset):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-be-passed-000000")
    proc, calls = _Proc(['Creating profile "default".\n', "Authorization URL (open on ...):\n", f"  {AUTH_URL}\n",
                         "Waiting for callback ...\n"]), []
    _fake_login(monkeypatch, proc, calls)
    st = antsetup.start_login()
    args, kw = calls[0]
    assert args[1:5] == ["auth", "login", "--no-browser", "--callback-port"]
    assert "ANTHROPIC_API_KEY" not in kw["env"] and kw["stdin"] is antsetup.subprocess.DEVNULL
    assert st["login"] == {"state": "running", "error": None, "url": AUTH_URL}
    proc.done.set()  # the person approved; ant exits 0
    assert _wait(lambda: antsetup.status()["login"]["state"] == "done")
    assert antsetup.status()["login"]["url"] is None


def test_sign_in_refuses_a_strange_link_and_says_so(monkeypatch, setup_reset):
    monkeypatch.setattr(antsetup, "URL_WAIT", 0.3)
    proc, calls = _Proc(["visit https://evil.example/oauth/authorize?redirect_uri=http://localhost:1/\n"]), []
    _fake_login(monkeypatch, proc, calls)
    st = antsetup.start_login()
    assert st["login"]["state"] == "failed" and st["login"]["url"] is None and proc.killed


def test_sign_in_needs_ant_first(monkeypatch, setup_reset):
    monkeypatch.setattr(service, "_find_ant", lambda: (None, False))
    with pytest.raises(antsetup.SetupError):
        antsetup.start_login()


def test_install_runs_anthropics_installer_without_touching_shell_files(monkeypatch, setup_reset):
    if antsetup.sys.platform == "win32":
        pytest.skip("the Mac/Linux path")
    seen = {}
    monkeypatch.setattr(antsetup, "_transport", httpx.MockTransport(
        lambda req: httpx.Response(200, text="#!/bin/sh\necho installer\n") if str(req.url) == antsetup.INSTALL_SH
        else httpx.Response(404)))

    def run(args, **kw):
        seen["args"], seen["env"] = args, kw["env"]
        seen["script"] = open(args[1]).read()
        return _Ran("", 0)

    monkeypatch.setattr(antsetup.subprocess, "run", run)
    monkeypatch.setattr(service, "ant_path", lambda: "/Users/jane/.local/bin/ant")
    monkeypatch.setattr(service, "_find_ant", lambda: (None, False))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-be-passed-000000")
    antsetup.start_install()
    assert _wait(lambda: antsetup.status()["install"]["state"] != "running")
    assert seen["script"].startswith("#!/bin/sh") and seen["args"][-1] == "--yes"
    assert seen["env"]["ANT_NO_MODIFY_PATH"] == "1" and "ANTHROPIC_API_KEY" not in seen["env"]
    assert "/opt/homebrew/bin" in seen["env"]["PATH"]
    st = antsetup.status()["install"]
    assert st == {"state": "done", "error": None}


def test_install_failure_shows_the_installers_last_words(monkeypatch, setup_reset):
    if antsetup.sys.platform == "win32":
        pytest.skip("the Mac/Linux path")
    monkeypatch.setattr(antsetup, "_transport", httpx.MockTransport(lambda req: httpx.Response(200, text="#!/bin/sh\n")))
    r = _Ran("", 1)
    r.stderr = "checking...\nant: another program named ant is in /usr/local/bin, so nothing was installed.\n"
    monkeypatch.setattr(antsetup.subprocess, "run", lambda args, **kw: r)
    antsetup.start_install()
    assert _wait(lambda: antsetup.status()["install"]["state"] == "failed")
    assert "nothing was installed" in antsetup.status()["install"]["error"]


def _zip(files):
    import io
    import zipfile

    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return b.getvalue()


@pytest.mark.parametrize("good", [True, False])
def test_windows_install_checks_the_checksum(monkeypatch, tmp_path, setup_reset, good):
    import hashlib

    zipped = _zip({"LICENSE": "x", "ant.exe": b"MZ fake exe"})
    digest = hashlib.sha256(zipped if good else b"other").hexdigest()

    def handler(req):
        u = str(req.url)
        if u == antsetup.VERSIONS:
            return httpx.Response(200, json={"cli": "2.22.0"})
        if u.endswith("ant_2.22.0_checksums.txt"):
            return httpx.Response(200, text=f"{'0' * 64}  ant_2.22.0_linux_amd64.tar.gz\n{digest}  ant_2.22.0_windows_amd64.zip\n")
        if u.endswith("/v2.22.0/ant_2.22.0_windows_amd64.zip"):
            return httpx.Response(200, content=zipped)
        return httpx.Response(404)

    monkeypatch.setattr(antsetup, "_transport", httpx.MockTransport(handler))
    monkeypatch.setattr(antsetup, "_windows_arch", lambda: "amd64")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    exe = tmp_path / "Programs" / "ant" / "ant.exe"
    if good:
        antsetup._install_windows()
        assert exe.read_bytes() == b"MZ fake exe"
    else:
        with pytest.raises(antsetup.SetupError) as e:
            antsetup._install_windows()
        assert "checksum" in str(e.value) and not exe.exists()


def test_setup_endpoints_are_local_only_and_plugin_gated(client, monkeypatch, setup_reset):  # noqa: F811
    _on(client)
    monkeypatch.setattr(service, "_find_ant", lambda: ("/opt/homebrew/bin/ant", False))
    st = client.get("/api/assistant/ant-setup").json()
    assert st["ant_found"] is True and st["install"]["state"] == "idle" and st["login"]["state"] == "idle"
    monkeypatch.setattr(antsetup, "start_login", lambda: (_ for _ in ()).throw(antsetup.SetupError("Install ant first.")))
    r = client.post("/api/assistant/ant-login", headers=H)
    assert r.status_code == 409 and r.json()["detail"] == "Install ant first."
    client.put("/api/plugins/assistant", json={"enabled": False}, headers=H)
    assert client.get("/api/assistant/ant-setup").status_code == 403
    assert client.post("/api/assistant/ant-install", headers=H).status_code == 403
