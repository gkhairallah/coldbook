"""What the page needs around the vault and the packet: the document's shape, the accounts Coldbook can fill in, the
refusal of recovery words, the reminder to make a new packet, and the made-up sample for demo mode and practice."""
from __future__ import annotations

import re
from datetime import date

from pydantic import BaseModel, Field
from sqlmodel import Session

from app.plugins.emergency import packet, vault

REFRESH_DAYS = 90

Short = Field(default="", max_length=200)
Long = Field(default="", max_length=5000)


class Letter(BaseModel):
    first: str = Long
    week: str = Long
    month: str = Long
    avoid: str = Long


class Account(BaseModel):
    ref: str = Short  # the account in Coldbook it was filled in from ("" = typed)
    name: str = Short
    institution: str = Short
    kind: str = Short
    owner: str = Short
    username: str = Short
    notes: str = Long


class Key(BaseModel):
    name: str = Short
    username: str = Short
    secret: str = Field(default="", max_length=500)
    notes: str = Long


class Place(BaseModel):
    name: str = Short
    where: str = Long
    notes: str = Long


class Person(BaseModel):
    name: str = Short
    role: str = Short
    phone: str = Short
    email: str = Short
    notes: str = Long


class Question(BaseModel):
    q: str = Field(default="", max_length=300)
    answers: list[str] = Field(default_factory=list, max_length=12)
    hint: str = Short


class Doc(BaseModel):
    owner: str = Short    # who writes it
    reader: str = Short   # who it's for
    packet_at: str = Field(default="", max_length=1000)  # where the copies of the file are: goes in the email and on the cards
    letter: Letter = Letter()
    accounts: list[Account] = Field(default_factory=list, max_length=500)
    keys: list[Key] = Field(default_factory=list, max_length=50)
    places: list[Place] = Field(default_factory=list, max_length=50)
    people: list[Person] = Field(default_factory=list, max_length=50)
    questions: list[Question] = Field(default_factory=list, max_length=8)
    need: int = Field(default=0, ge=0, le=8)  # how many must be right (0 = all)


START_LETTER = Letter(
    first="Take a breath. Nothing here has to be done today, and nothing is lost by waiting.\n\n"
          "1. Call the people listed below. They know this packet exists.\n"
          "2. Keep my phone charged and keep its number active. Sign-in codes arrive there.\n"
          "3. Don't erase or give away my computer, phone or hardware wallet.",
    week="1. Ask the lawyer what you can do under the power of attorney.\n"
         "2. Tell the banks. They will explain their own steps.\n"
         "3. Check that the mortgage, insurance and utilities are still being paid.",
    month="Go through the accounts one at a time with the lawyer and the accountant. Talk to the accountant before "
          "selling anything, because the tax depends on how and when it's done.",
    avoid="Don't move the crypto alone or in a hurry. Sit with someone from the list below.\n"
          "Never type the recovery words into a computer, a phone or a website, and never read them to anyone who calls.",
)


def blank() -> dict:
    return {"doc": Doc(letter=START_LETTER).model_dump(), "codes": packet.new_codes(), "rev": 1}


# ---------------------------------------------------------------- recovery words are refused

_KEYLIKE = re.compile(r"\b[xyztuvLM](?:prv|tpv)[1-9A-HJ-NP-Za-km-z]{50,}|\b(?:0x)?[0-9a-fA-F]{64}\b|-----BEGIN [A-Z ]*PRIVATE KEY")
RUN = 12  # the shortest recovery phrase


def _strings(v):
    if isinstance(v, str):
        yield v
    elif isinstance(v, dict):
        for x in v.values():
            yield from _strings(x)
    elif isinstance(v, list):
        for x in v:
            yield from _strings(x)


def has_recovery_words(text: str) -> bool:
    """A run of 12 or more words that are all on the recovery word list (numbers and punctuation between them don't
    matter), or a private key. A passphrase can be any text, so only the page's own words warn about that."""
    from embit.bip39 import WORDLIST

    if _KEYLIKE.search(text):
        return True
    words, run = set(WORDLIST), 0
    for w in re.findall(r"[^\W\d_]+", text.lower()):
        run = run + 1 if w in words else 0
        if run >= RUN:
            return True
    return False


def refuse_recovery_words(doc: dict) -> None:
    # A phrase may be typed one word per box, so lists are also read as one text.
    whole = [" ".join(_strings(doc.get(k) or [])) for k in ("keys", "places")]
    if any(has_recovery_words(t) for t in [*_strings(doc), *whole]):
        raise vault.VaultError("This looks like recovery words or a private key. They never belong in this packet: "
                               "write down where the paper is instead. Nothing was saved.", 422)


# ---------------------------------------------------------------- accounts from Coldbook

def known_accounts(s: Session) -> list[dict]:
    """Every account Coldbook knows, as rows to fill in: names, institutions and owners only, no amounts."""
    from app.api.networth import networth
    from app.api.routes import _has_coinbase
    from app.assets import ASSETS
    from app.services import accounts as acc
    from app.services.networth import CATEGORIES
    from app.services.ownership import Shares

    nw, sh = networth(s), Shares(s, "all")
    out: list[dict] = []

    def add(ref, own_key, name, institution="", kind=""):
        i = sh.info(own_key)
        owner = i["business_name"] or ("" if i["include"] else "Not mine")
        out.append(Account(ref=ref, name=(name or kind or "Account")[:200], institution=(institution or "")[:200],
                           kind=(kind or "")[:200], owner=owner[:200]).model_dump())

    label = lambda c: CATEGORIES[c][0] if c in CATEGORIES else ""  # noqa: E731
    for a in nw["accounts"]:
        add(f"copilot:{a['id']}", "copilot:" + a["id"], a["name"], a.get("institution"), label(a.get("category")))
    for a in nw["ledger"]:
        add(f"book:{a['id']}", a["own_key"], a["name"], a["institution"], a["category_label"])
    for m in nw["manual"]:
        add(f"manual:{m['id']}", f"manual:{m['id']}", m["name"], "", label(m["category"]))
    for h in nw["properties"]:
        add(f"property:{h['id']}", f"property:{h['id']}", h["label"], "", "Property")
    if nw["metals"]["by_metal"]:
        add("metals", "metals", "Gold, silver and other metals", "", "Metals")
    try:
        for a in acc.stored_accounts():
            aid = acc.account_id_of(a)
            add(f"wallet:{aid}", f"ledger:{aid}", a.label, "Ledger hardware wallet", ASSETS[a.asset].name)
    except acc.KeychainUnavailable:
        pass
    if _has_coinbase():
        for pid, p in acc.PORTFOLIOS.items():
            if pid == "primary" or acc.portfolio_configured(pid):
                add(f"coinbase:{pid}", p["own_key"], f"Coinbase {p['label']}", "Coinbase", "Crypto exchange")
    return out


# ---------------------------------------------------------------- what is due

def status(s: Session, session: str) -> dict:
    """Readable without the emergency password: dates and counts, nothing you wrote."""
    from app import demo

    if demo.ACTIVE:
        return {"exists": True, "open": True, "packet_made": demo_content()["made"], "changed": False,
                "new_accounts": 0, "due": False, "reason": ""}
    m = vault.meta()
    made = m.get("packet_made")
    out = {"exists": vault.exists(), "open": vault.is_open(session), "packet_made": made,
           "changed": bool(made and m.get("rev") != m.get("packet_rev")), "new_accounts": 0, "due": False, "reason": ""}
    if not out["exists"]:
        return out
    if not made:
        return {**out, "due": True, "reason": "No emergency packet has been made yet."}
    known = set(m.get("known", []))
    out["new_accounts"] = sum(1 for a in known_accounts(s) if a["ref"] not in known)
    if out["changed"]:
        out["reason"] = "You changed something since you made the packet."
    elif out["new_accounts"]:
        n = out["new_accounts"]
        out["reason"] = f"{n} account{'s have' if n > 1 else ' has'} been added to Coldbook since you made the packet."
    elif (date.today() - date.fromisoformat(made)).days >= REFRESH_DAYS:
        out["reason"] = f"The packet is more than {REFRESH_DAYS} days old."
    out["due"] = bool(out["reason"])
    return out


# ---------------------------------------------------------------- the packet's content

def packet_content(doc: dict) -> dict:
    """What goes into the file: the document without its page-only fields and empty rows."""
    keep = lambda rows, *keys: [r for r in rows if any((r.get(k) or "").strip() for k in keys)]  # noqa: E731
    questions = [{**q, "answers": [a for a in q["answers"] if a.strip()]} for q in doc["questions"] if q["q"].strip()]
    questions = [q for q in questions if q["answers"]]  # one nobody could answer is left out
    return {
        "owner": doc["owner"], "reader": doc["reader"], "letter": doc["letter"],
        "accounts": [{k: v for k, v in a.items() if k != "ref"} for a in keep(doc["accounts"], "name", "institution")],
        "keys": keep(doc["keys"], "name", "secret"), "places": keep(doc["places"], "name", "where"),
        "people": keep(doc["people"], "name", "phone", "email"),
        "questions": questions, "need": min(doc["need"] or len(questions), len(questions)),
    }


def demo_doc() -> dict:
    """Made-up content for demo mode and the practice packet."""
    return Doc(
        owner="Jane", reader="Sam", packet_at="The blue USB stick in the kitchen drawer, and a copy in your email from me",
        letter=START_LETTER,
        people=[Person(name="Alex Example", role="Lawyer", phone="555-0100", email="alex@example.com", notes="Has code B in our file."),
                Person(name="Robin Example", role="Friend who knows crypto", phone="555-0101", notes="Call before touching the hardware wallet.")],
        keys=[Key(name="Password manager", username="jane@example.com", secret="correct-horse-battery-staple", notes="Opens every other password."),
              Key(name="Phone passcode", secret="135790", notes="Sign-in codes arrive on this phone. Keep the number active."),
              Key(name="Computer", username="jane", secret="made-up-password-1")],
        places=[Place(name="Hardware wallet", where="Desk, top drawer", notes="Don't open it alone. Call Robin first."),
                Place(name="Recovery words", where="Bank box 12, Example Bank, Main Street"),
                Place(name="Wallet passphrase", where="Sealed envelope with Alex",
                      notes="The recovery words alone open a wallet that looks empty. The coins show only with this passphrase too.")],
        accounts=[Account(name="Everyday Checking", institution="First Harbor Bank", kind="Bank account", owner="Joint", username="jane.doe", notes="You are on this account already."),
                  Account(name="Brokerage", institution="Example Invest", kind="Investments", username="jane.doe", notes="Ask for the estates team."),
                  Account(name="Business account", institution="First Harbor Bank", kind="Bank account", owner="Acme LLC", notes="Belongs to the company. Call Alex.")],
        questions=[Question(q="Where did we go for our first trip together?", answers=["Lisbon", "Lisboa"], hint="Yellow trams")],
    ).model_dump()


_demo: dict = {}


def demo_content() -> dict:
    if not _demo:
        _demo.update(doc=demo_doc(), codes=packet.new_codes(), rev=1, made=date.today().isoformat())
    return _demo
