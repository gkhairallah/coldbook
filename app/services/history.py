"""Net worth history: a daily snapshot of every counted item, so today can be compared with the past.

One Snapshot row per item per local calendar day (the computer's own date, like manual accounts and recurring
buys). The items, their values and their sign are exactly what net worth counts (app/services/networth.py
`items`): a Ledger account, one currency of a Coinbase portfolio, a Copilot account, a manual account, an
account from the Accounts page, a property, one metal. Rows hold the FULL value; the All / Mine / entity views are applied when history is read,
with the shares as they are now (app/services/ownership.py).

Writing
  take_snapshot  today's rows, written again (in place) by every later snapshot of the same day. An item held
                 but without a price right now is skipped, never written as zero.
  backfill       once: rebuilds the days before the first snapshot from what the app already knows.
                   crypto      balances from the stored transactions (Ledger per account, Coinbase per portfolio
                               and currency), worked back from today's balance, times the daily close. Only for
                               an item whose transactions add up to today's balance; others are left out.
                   manual      each account's balance history, the last known balance carried forward.
                   accounts    (the Accounts page) each account's balance points and transactions; not the ones
                               with holdings, whose past prices aren't known.
                   properties  dated estimates only (yours and RentCast's), the latest one carried forward.
                   Metals have no history to rebuild from: they start at the first snapshot. Copilot accounts have
                   their own backfill (`backfill_copilot`), from Copilot's balance history, run by the Copilot sync.
                 Daily for the last DAILY_DAYS days and weekly before that, back to the first record. Rows are
                 marked `backfilled`. A day and coin without a price is skipped.

Reading
  A "snapshot day" is a day with at least one row. Series have one point per snapshot day, and `value_at` uses the
  latest snapshot day on or before the day asked for. Every series reports `first_day`, the first day it has a
  value, so a period that starts earlier can be labelled as partial; `first_live_day` is the first day recorded
  as it happened (complete), earlier days being backfilled (crypto, manual accounts and dated property values only).
"""
from __future__ import annotations

import json
import logging
import threading
from bisect import bisect_right
from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal

from sqlalchemy import and_, func, not_, or_
from sqlmodel import Session, select

from app.models import (CoinbaseAccount, CoinbaseTx, ManualAccount, ManualBalance, Property, PropertyEstimate,
                        Setting, Snapshot, Source, Transaction, TxType, utcnow)
from app.services import fx, region
from app.services.networth import CATEGORIES, own_key
from app.services.ownership import Shares, scale

log = logging.getLogger(__name__)

BACKFILL_KEY = "history:backfill"  # Setting: JSON {"done": bool, "attempts": n, ...}
DAILY_DAYS = 400  # backfill: one point a day this far back, one a week before that
MAX_ATTEMPTS = 5  # backfill gives up on missing prices after this many tries
_lock = threading.Lock()  # one writer at a time (after-sync hook, daily job, the API)


def today() -> date:
    return datetime.now().date()  # this computer's local date


def _local_day(ts: datetime, tz: tzinfo | None) -> date:
    ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(tz).date()


# ---------------------------------------------------------------------------
# Today's snapshot
# ---------------------------------------------------------------------------


def take_snapshot(session: Session, day: date | None = None, prices=None) -> dict:
    """Write (or update) the day's row for every item net worth counts right now."""
    from app.services import networth

    day = day or today()
    with _lock:
        items = networth.items(session, prices)
        old = {(r.kind, r.ref): r for r in session.exec(select(Snapshot).where(Snapshot.day == day)).all()}
        held, written, unpriced, total = set(), 0, 0, 0.0
        for it in items:
            key = (it["kind"], it["ref"])
            held.add(key)
            if it["value_usd"] is None:
                unpriced += 1  # an earlier row of the same day, if any, stays
                continue
            row = old.get(key) or Snapshot(day=day, kind=it["kind"], ref=it["ref"])
            row.label, row.category, row.asset = it["label"], it["category"], it["asset"]
            row.quantity, row.price, row.currency = it["quantity"], it["price"], region.currency()
            row.value_usd, row.backfilled, row.created_at = round(it["value_usd"], 2), False, utcnow()
            session.add(row)
            written += 1
            total += row.value_usd
        for key, row in old.items():
            if key not in held:  # sold, closed or removed since the day's earlier snapshot
                session.delete(row)
        session.commit()
    return {"day": day.isoformat(), "items": written, "unpriced": unpriced, "net_worth_usd": round(total, 2)}


# ---------------------------------------------------------------------------
# Backfill
# ---------------------------------------------------------------------------


def _backfill_state(session: Session) -> dict:
    row = session.get(Setting, BACKFILL_KEY)
    try:
        return json.loads(row.value) if row else {}
    except ValueError:
        return {}


def backfill_needed(session: Session) -> bool:
    return not _backfill_state(session).get("done")


class _Track:
    """One item's past: its balance (or value) at the end of each day something changed."""

    def __init__(self, kind: str, ref: str, label: str, category: str, asset: str | None = None,
                 priced: bool = True) -> None:
        self.kind, self.ref, self.label, self.category, self.asset = kind, ref, label, category, asset
        self.priced = priced  # False: `at` is a coin amount that still needs the day's price
        self.days: list[date] = []
        self.values: list[float] = []

    def at(self, day: date) -> float | None:
        i = bisect_right(self.days, day)
        return self.values[i - 1] if i else None


def _from_deltas(track: _Track, deltas: list[tuple[date, Decimal]], current: Decimal, unit: Decimal) -> bool:
    """Fill `track` with end-of-day amounts worked back from today's balance. False when the transactions don't
    add up to that balance (history is missing), so nothing made up is written."""
    if not deltas or any(d.is_nan() for _, d in deltas):
        return False
    start = current - sum((d for _, d in deltas), Decimal(0))  # what was held before the first transaction: ~0
    running, top, by_day = start, abs(current), {}
    for day, d in sorted(deltas, key=lambda x: x[0]):
        running += d
        by_day[day] = running
        top = max(top, abs(running))
    slack = max(top * Decimal("0.0001"), unit * Decimal("0.00000001"))
    if abs(start) > slack or any(bal < -slack for bal in by_day.values()):
        return False
    for day, bal in by_day.items():
        track.days.append(day)
        track.values.append(float(bal / unit) if bal > 0 else 0.0)
    return True


def _crypto_tracks(session: Session, tz: tzinfo | None) -> tuple[list[_Track], list[str]]:
    from app.api import routes
    from app.assets import ASSETS, HELD, STABLECOINS
    from app.services.accounts import PORTFOLIOS
    from app.services.sync import ledger_accounts, token_accounts
    from app.services.utxo import signed_delta

    tracks, skipped = [], []
    # Ledger: per account, from the per-account changes the sync stores with every transaction.
    # Keyed by account and coin, because an Ethereum account can also hold dollar stablecoins.
    accounts = {(x["account"], x["asset"]): x for x in ledger_accounts(session) + token_accounts(session)
                if x["asset"] in HELD}
    per_asset: dict[str, list[str]] = {}
    for acct, asset in accounts:
        per_asset.setdefault(asset, []).append(acct)
    deltas: dict[tuple[str, str], list[tuple[date, Decimal, bool]]] = {k: [] for k in accounts}
    for t in session.exec(select(Transaction).where(Transaction.source == Source.LEDGER)).all():
        day = _local_day(t.timestamp_utc, tz)
        try:
            per = json.loads(t.accounts) if t.accounts else None
        except ValueError:
            per = None
        if per is None:  # stored before per-account changes were kept: only unambiguous with one account
            only = per_asset.get(t.asset) or []
            per = {only[0]: signed_delta(t)} if len(only) == 1 else {a: None for a in only}
        for acct, d in per.items():
            if (acct, t.asset) in deltas:
                deltas[(acct, t.asset)].append((day, Decimal(d) if d is not None else Decimal("NaN"), t.confirmed))
    labels = routes._account_labels()
    for key, x in accounts.items():
        acct, a = key[0], HELD[x["asset"]]
        if a.code in STABLECOINS:  # the same ref and label as networth.items
            ref, label = f"ledger:{acct}:{a.code}", f"{labels.get(acct) or 'Ethereum'} {a.code}"
        else:
            ref, label = "ledger:" + acct, labels.get(acct) or f"{a.name} ({x['account_type'] or 'Ledger'})"
        tr = _Track("crypto", ref, label, "crypto", a.code, priced=False)
        every = [(day, d) for day, d, _ in deltas[key]]
        confirmed = [(day, d) for day, d, ok in deltas[key] if ok]  # the balance may not count pending ones yet
        if _from_deltas(tr, every, Decimal(x["base"]), Decimal(a.base)) \
                or _from_deltas(tr, confirmed, Decimal(x["base"]), Decimal(a.base)):
            tracks.append(tr)
        elif every or x["base"]:
            skipped.append(tr.ref)

    if not region.has("coinbase"):
        return tracks, skipped
    # Coinbase: per portfolio and currency, from Coinbase's own completed transactions (cash included).
    current: dict[tuple[str, str], Decimal] = {}
    for r in session.exec(select(CoinbaseAccount)).all():
        if r.portfolio in PORTFOLIOS:
            current[(r.portfolio, r.currency)] = current.get((r.portfolio, r.currency), Decimal(0)) + Decimal(r.balance)
    cb: dict[tuple[str, str], list[tuple[date, Decimal]]] = {}
    for c in session.exec(select(CoinbaseTx).where(CoinbaseTx.status == "completed")).all():
        if c.portfolio in PORTFOLIOS and (c.currency in ASSETS or c.currency in routes.CASH):
            cb.setdefault((c.portfolio, c.currency), []).append((_local_day(c.created_at, tz), Decimal(c.amount)))
    for (port, cur), ds in sorted(cb.items()):
        name = "Coinbase" if port == "primary" else f"Coinbase {PORTFOLIOS[port]['label']}"
        tr = _Track("crypto", f"{PORTFOLIOS[port]['own_key']}:{cur}", f"{name} {cur}", "crypto", cur, priced=False)
        if _from_deltas(tr, ds, current.get((port, cur), Decimal(0)), Decimal(1)):
            tracks.append(tr)
        else:
            skipped.append(tr.ref)
    return tracks, skipped


def started_by_move(session: Session, tz: tzinfo | None = None) -> dict[str, tuple[date, set[str]]]:
    """Ledger wallets that got their first coins from your other Ledger accounts, oldest first: snapshot ref ->
    (that day, the refs the coins came from). Only wallets whose transactions explain their balance, so it's known
    that they held nothing before."""
    from app.assets import STABLECOINS

    known = {t.ref for t in _crypto_tracks(session, tz)[0]}
    seen: set[str] = set()
    out: dict[str, tuple[date, set[str]]] = {}
    for t in session.exec(select(Transaction).where(Transaction.source == Source.LEDGER)
                          .order_by(Transaction.timestamp_utc, Transaction.id)).all():
        try:
            per = json.loads(t.accounts) if t.accounts else {}
        except ValueError:
            continue
        tail = f":{t.asset}" if t.asset in STABLECOINS else ""
        refs = {f"ledger:{a}{tail}": d for a, d in per.items()}
        for ref, d in refs.items():
            if d > 0 and ref in known and ref not in seen and t.tx_type == TxType.SELF_TRANSFER:
                out[ref] = (_local_day(t.timestamp_utc, tz), {r for r, x in refs.items() if x < 0})
        seen |= set(refs)
    return out


def _manual_tracks(session: Session) -> list[_Track]:
    out = []
    for a in session.exec(select(ManualAccount).order_by(ManualAccount.id)).all():
        if not a.counted:
            continue
        tr = _Track("manual", f"manual:{a.id}", a.name, a.category, region.currency())
        for h in session.exec(select(ManualBalance).where(ManualBalance.account_id == a.id)
                              .order_by(ManualBalance.as_of, ManualBalance.id)).all():
            value = -abs(h.balance) if a.category == "loan" else h.balance
            if tr.days and tr.days[-1] == h.as_of:
                tr.values[-1] = value
            else:
                tr.days.append(h.as_of)
                tr.values.append(value)
        if tr.days:
            out.append(tr)
    return out


def _ledger_tracks(session: Session, until: date) -> list[_Track]:
    """Accounts kept on the Accounts page: the balance on every day it changed, from their balance points and
    transactions. An account with holdings has no past prices, so it starts at the first snapshot."""
    from app.models import LedgerAccount
    from app.services import ledger as book

    out = []
    for a in session.exec(select(LedgerAccount).order_by(LedgerAccount.id)).all():
        if not (a.counted and not a.closed and a.currency == region.currency()) or book.mirrored(a):
            continue  # a Copilot mirror's history is its Copilot account's (kind copilot), see backfill_copilot
        tr = _Track("ledger", f"{book.REF}{a.id}", a.name, a.category, a.currency)
        for day, value in book.daily_track(session, a, until):
            tr.days.append(day)
            tr.values.append(value)
        if tr.days:
            out.append(tr)
    return out


def _property_tracks(session: Session, tz: tzinfo | None) -> list[_Track]:
    from app.services.properties import _excluded

    out = []
    for p in session.exec(select(Property).order_by(Property.id)).all():
        if p.override_value is not None:
            continue  # your own value has no date: nothing honest to say about the past
        ex = _excluded(p)
        dated = [(e.as_of, e.value) for e in session.exec(
            select(PropertyEstimate).where(PropertyEstimate.property_id == p.id)).all() if f"e{e.id}" not in ex]
        if p.rentcast_value and p.rentcast_at and "rentcast" not in ex and region.has("us_home_values"):
            dated.append((p.rentcast_at, p.rentcast_value))
        tr = _Track("property", f"property:{p.id}", p.label, "property", region.currency())
        for ts, value in sorted(dated, key=lambda x: (x[0] if x[0].tzinfo else x[0].replace(tzinfo=timezone.utc))):
            day = _local_day(ts, tz)
            if tr.days and tr.days[-1] == day:
                tr.values[-1] = value
            else:
                tr.days.append(day)
                tr.values.append(value)
        if tr.days:
            out.append(tr)
    return out


def _backfill_days(first: date, last: date) -> list[date]:
    """Every day of the last DAILY_DAYS up to `last`, then one day a week back to `first`."""
    daily_from = max(first, last - timedelta(days=DAILY_DAYS - 1))
    days = [daily_from + timedelta(days=i) for i in range((last - daily_from).days + 1)]
    d = daily_from - timedelta(days=7)
    while d >= first:
        days.append(d)
        d -= timedelta(days=7)
    return sorted(days)


def backfill(session: Session, prices=None, today_: date | None = None, tz: tzinfo | None = None) -> dict:
    """Rebuild the days before the first recorded snapshot (see the module notes). Runs once: it marks itself
    done in Setting, except when prices couldn't be fetched (it then tries again, MAX_ATTEMPTS times at most)
    or when there is nothing to rebuild from yet. Never changes a row that is already there."""
    from app.api import routes
    from app.assets import ASSETS

    state = _backfill_state(session)
    if state.get("done"):
        return {"ran": False, "reason": "already done"}
    with _lock:
        first_live = session.exec(select(func.min(Snapshot.day)).where(Snapshot.backfilled == False)).one()  # noqa: E712
        last = (first_live or today_ or today()) - timedelta(days=1)
        crypto, skipped = _crypto_tracks(session, tz)
        tracks = crypto + _manual_tracks(session) + _ledger_tracks(session, last) + _property_tracks(session, tz)
        if not tracks and not skipped:
            return {"ran": False, "reason": "nothing to rebuild from yet"}
        tracks = [t for t in tracks if t.days[0] <= last]
        days = _backfill_days(min(t.days[0] for t in tracks), last) if tracks else []

        closes: dict[str, dict[date, float]] = {}
        failed = []
        prices = prices or routes._prices
        for asset in sorted({t.asset for t in tracks if not t.priced and t.asset in ASSETS}):
            need = [d for d in days if any(t.asset == asset and not t.priced and t.at(d) for t in tracks)]
            closes[asset] = prices.daily_closes(session, asset, need) if need else {}
            if need and not closes[asset]:
                failed.append(asset)

        rates = fx.Rates(session) if region.currency() != "USD" else None  # closes are in US dollars
        if rates and any(not t.priced for t in tracks) and not rates.days:
            failed.append("CAD")  # no exchange rates yet: try again later, like missing prices
        have = {(r[0], r[1], r[2]) for r in session.exec(select(Snapshot.day, Snapshot.kind, Snapshot.ref)).all()}
        rows = 0
        for day in days:
            for t in tracks:
                v = t.at(day)
                if v is None or (day, t.kind, t.ref) in have:
                    continue
                qty = price = None
                if not t.priced:
                    if not v:
                        continue  # nothing held that day
                    qty, price = v, 1.0 if t.asset in routes.CASH else closes.get(t.asset, {}).get(day)
                    if rates and price is not None:
                        rate = rates.home(day)
                        price = price * rate if rate else None
                    if price is None:
                        continue  # no price for that day and coin: skipped, never guessed
                    v = qty * price
                session.add(Snapshot(day=day, kind=t.kind, ref=t.ref, label=t.label, category=t.category,
                                     asset=t.asset, quantity=qty, price=price, value_usd=round(v, 2),
                                     currency=region.currency(), backfilled=True))
                rows += 1
        attempts = int(state.get("attempts", 0)) + 1
        done = not failed or attempts >= MAX_ATTEMPTS
        state = {"done": done, "attempts": attempts, "at": utcnow().isoformat(),
                 "from": days[0].isoformat() if days else None, "to": days[-1].isoformat() if days else None,
                 "rows": int(state.get("rows", 0)) + rows, "skipped": skipped, "no_prices": failed}
        row = session.get(Setting, BACKFILL_KEY) or Setting(key=BACKFILL_KEY, value="")
        row.value = json.dumps(state)
        session.add(row)
        session.commit()
    log.info("History backfill: %d row(s) for %d day(s)%s%s", rows, len(days),
             f"; left out (transactions don't add up to the balance): {len(skipped)}" if skipped else "",
             f"; no prices for {', '.join(failed)}" if failed else "")
    return {"ran": True, **state}


# ---------------------------------------------------------------------------
# Copilot accounts: their own balance history (Copilot plugin)
# ---------------------------------------------------------------------------

def redraw_ledger_account(session: Session, account_id: int, today_: date | None = None) -> int:
    """Redraw one Accounts-page account's past in history from what it holds now: its starting balance, every
    dated balance and its transactions. The one-time backfill ran long ago, so without this a new account, or a
    balance entered for a past day, would only count from today and Performance couldn't show its change.

    Writes the account's value on every day that already has a snapshot, up to yesterday (today's row is the
    live snapshot's), and drops its rows from before it existed. Other items are never touched. An account with
    holdings (no record of past prices), a Copilot mirror, or one net worth doesn't count is left as it is.
    Returns how many rows changed."""
    from app.models import LedgerAccount
    from app.services import ledger as book

    a = session.get(LedgerAccount, account_id)
    if a is None or book.mirrored(a) or not (a.counted and not a.closed and a.currency == region.currency()) \
            or book.holdings_of(session, a):
        return 0
    last = (today_ or today()) - timedelta(days=1)
    ref = f"{book.REF}{a.id}"
    with _lock:
        tr = _Track("ledger", ref, a.name, a.category, a.currency)
        for day, value in book.daily_track(session, a, last):
            tr.days.append(day)
            tr.values.append(value)
        mine = {r.day: r for r in session.exec(select(Snapshot).where(
            Snapshot.kind == "ledger", Snapshot.ref == ref, Snapshot.day <= last)).all()}
        days = set(session.exec(select(Snapshot.day).where(Snapshot.day <= last).distinct()).all())
        changed = 0
        for day in sorted(days | set(mine)):
            v = tr.at(day)
            row = mine.get(day)
            if v is None:
                if row is not None:  # before the account existed (its start moved later)
                    session.delete(row)
                    changed += 1
                continue
            v = round(v, 2)
            if row is None:
                row = Snapshot(day=day, kind="ledger", ref=ref, backfilled=True)
            elif row.value_usd == v and row.label == a.name and row.currency == a.currency:
                continue
            row.label, row.category, row.asset, row.quantity, row.price = a.name, a.category, a.currency, None, None
            row.value_usd, row.currency, row.created_at = v, a.currency, utcnow()
            session.add(row)
            changed += 1
        session.commit()
    if changed:
        log.info("History: redrew %d day(s) of %s", changed, ref)
    return changed


LEDGER_REDRAWN_KEY = "history:ledger_redrawn"  # Setting: the one-time redraw of every Accounts-page account ran


def redraw_ledger_once(session: Session) -> int:
    """Once (LEDGER_REDRAWN_KEY): redraw every Accounts-page account, for the ones added, or given past balances,
    before each change redrew its own (0.8.10)."""
    from app.models import LedgerAccount

    if session.get(Setting, LEDGER_REDRAWN_KEY) is not None:
        return 0
    n = sum(redraw_ledger_account(session, aid) for aid in session.exec(select(LedgerAccount.id)).all())
    session.add(Setting(key=LEDGER_REDRAWN_KEY, value=utcnow().isoformat()))
    session.commit()
    return n


COPILOT_BACKFILL_KEY = "history:copilot_backfill"  # Setting: JSON {"done": bool, ...}; separate from BACKFILL_KEY


def copilot_backfill_needed(session: Session) -> bool:
    row = session.get(Setting, COPILOT_BACKFILL_KEY)
    try:
        return not (json.loads(row.value) if row else {}).get("done")
    except ValueError:
        return True


def reset_copilot_backfill(session: Session) -> None:
    """Run it again at the next Copilot sync (the plugin was turned on)."""
    row = session.get(Setting, COPILOT_BACKFILL_KEY)
    if row is not None:
        session.delete(row)


def backfill_copilot(session: Session, points: dict[str, list[tuple[date, float]]], today_: date | None = None) -> dict:
    """The days before each Copilot account's first live snapshot, from Copilot's own balance history (`points`:
    {Copilot account id: [(day, balance as Copilot reports it)]}). Same item as the live rows (kind `copilot`, ref
    `copilot:<id>`, the same sign: a debt negative), marked `backfilled`, the last known balance carried forward,
    daily for the last DAILY_DAYS days before that first live day and weekly before that. Only the accounts net
    worth counts right now. Never changes a row that is already there. Runs once (COPILOT_BACKFILL_KEY), again
    when the plugin is turned on."""
    from app.api.networth import _copilot
    from app.models import CopilotAccount
    from app.plugins.copilot_money.service import signed_value

    rows = 0
    accounts = 0
    with _lock:
        live = dict(session.exec(select(Snapshot.ref, func.min(Snapshot.day))
                                 .where(Snapshot.kind == "copilot", Snapshot.backfilled == False)  # noqa: E712
                                 .group_by(Snapshot.ref)).all())
        have = {(r[0], r[1]) for r in session.exec(select(Snapshot.day, Snapshot.ref)
                                                   .where(Snapshot.kind == "copilot")).all()}
        for v in _copilot(session)["accounts"]:
            if not (v["included"] and not v["linked_property"] and v["currency"] == region.currency()
                    and v["category"] in CATEGORIES):
                continue  # not in net worth: no history either (the same rule as networth.items)
            hist = sorted(points.get(v["id"]) or [])
            a = session.get(CopilotAccount, v["id"])
            if not hist or a is None:
                continue
            ref = "copilot:" + a.id
            last = (live.get(ref) or today_ or today()) - timedelta(days=1)
            if hist[0][0] > last:
                continue
            tr = _Track("copilot", ref, a.name, a.category, "USD")
            for day, bal in hist:
                tr.days.append(day)
                tr.values.append(signed_value(CopilotAccount(id=a.id, name=a.name, category=a.category, balance=bal)))
            n = 0
            for day in _backfill_days(tr.days[0], last):
                val = tr.at(day)
                if val is None or (day, ref) in have:
                    continue
                session.add(Snapshot(day=day, kind="copilot", ref=ref, label=a.name, category=a.category, asset="USD",
                                     value_usd=round(val, 2), backfilled=True))
                n += 1
            rows += n
            accounts += 1 if n else 0
        state = {"done": True, "at": utcnow().isoformat(), "rows": rows, "accounts": accounts}
        row = session.get(Setting, COPILOT_BACKFILL_KEY) or Setting(key=COPILOT_BACKFILL_KEY, value="")
        row.value = json.dumps(state)
        session.add(row)
        session.commit()
    log.info("Copilot history backfill: %d row(s) for %d account(s)", rows, accounts)
    return state


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _iso(d: date | None) -> str | None:
    return d.isoformat() if d else None


def _shown_here() -> list:
    """Which rows count in your country: not the parts switched off there (Coinbase and Copilot in Canada), and of
    the Accounts page only accounts in the home currency, as net worth does."""
    out = [or_(Snapshot.kind != "ledger", Snapshot.asset == None, Snapshot.asset == region.currency())]  # noqa: E711
    if not region.has("coinbase"):
        out.append(not_(and_(Snapshot.kind == "crypto", Snapshot.ref.startswith("coinbase"))))
    if not region.has("copilot"):
        out.append(Snapshot.kind != "copilot")
    return out


def _in_region(session: Session, rows: list[Snapshot]) -> list[Snapshot]:
    """Rows recorded before you changed your country hold the other currency. Coins and metals are converted at
    that day's exchange rate (a day without one is left out); values you entered yourself are kept as entered."""
    cur = region.currency()
    if all(r.currency == cur for r in rows):
        return rows
    rates, out = fx.Rates(session), []
    for r in rows:
        if r.currency == cur or r.kind not in ("crypto", "metals"):
            out.append(r)
            continue
        rate = rates.between(r.currency, cur, r.day)
        if rate is None:
            continue
        # A copy, never the stored row: nothing here is written back.
        out.append(Snapshot(**{**r.model_dump(exclude={"id"}), "currency": cur,
                               "price": None if r.price is None else r.price * rate,
                               "value_usd": round(r.value_usd * rate, 2)}))
    return out


class _View:
    """Snapshot rows of a period, each scaled to the view (rows outside a Mine / entity view dropped)."""

    def __init__(self, session: Session, view: str = "all", start: date | None = None, end: date | None = None,
                 kind: str | None = None, ref: str | None = None) -> None:
        self.s, self.view, self.sh = session, view, Shares(session, view)
        q = select(Snapshot).where(*_shown_here())
        if start:
            q = q.where(Snapshot.day >= start)
        if end:
            q = q.where(Snapshot.day <= end)
        if kind is not None:
            q = q.where(Snapshot.kind == kind)
        if ref is not None:
            q = q.where(Snapshot.ref == ref)
        rows = _in_region(session, session.exec(q.order_by(Snapshot.day, Snapshot.kind, Snapshot.ref)).all())
        self.rows = [(r, self.factor(r.ref)) for r in rows]
        self.rows = [(r, f) for r, f in self.rows if self.shown(f)]
        self.days = sorted({r.day for r, _ in self.rows})
        # Where each item's history starts, whatever period was asked for.
        self.first: dict[tuple[str, str], date] = {}
        self.first_cat: dict[str, date] = {}
        for k, rf, cat, d in session.exec(select(Snapshot.kind, Snapshot.ref, Snapshot.category, func.min(Snapshot.day))
                                          .where(*_shown_here())
                                          .group_by(Snapshot.kind, Snapshot.ref, Snapshot.category)).all():
            if self.shown(self.factor(rf)):
                self.first[(k, rf)] = min(d, self.first.get((k, rf), d))
                self.first_cat[cat] = min(d, self.first_cat.get(cat, d))
        self.first_day = min(self.first.values()) if self.first else None
        self.first_live_day = session.exec(select(func.min(Snapshot.day)).where(Snapshot.backfilled == False)).one()  # noqa: E712

    def factor(self, ref: str) -> float:
        return self.sh.effective(own_key(ref))

    def shown(self, f: float) -> bool:
        return not self.sh.filtering or f > 0

    def by_day(self) -> dict[date, list[tuple[Snapshot, float]]]:
        out: dict[date, list] = {d: [] for d in self.days}
        for r, f in self.rows:
            out[r.day].append((r, f))
        return out

    def head(self, group: str) -> dict:
        return {"view": self.view, "group": group, "first_day": _iso(self.first_day),
                "first_live_day": _iso(self.first_live_day), "last_day": _iso(self.days[-1] if self.days else None),
                "days": [d.isoformat() for d in self.days]}


def _sums(rows: list[tuple[Snapshot, float]]) -> tuple[dict[str, float], dict[str, float]]:
    """(per category, totals) of one day's rows, with net worth's own rules for assets and liabilities."""
    cats: dict[str, float] = {}
    for r, f in rows:
        cats[r.category] = cats.get(r.category, 0.0) + r.value_usd * f
    cats = {c: round(v, 2) for c, v in cats.items()}
    return cats, {
        "net_worth": round(sum(cats.values()), 2),
        "assets": round(sum(v for c, v in cats.items() if not _liability(c) and v > 0), 2),
        "liabilities": round(-sum(v for c, v in cats.items() if _liability(c)), 2),
    }


def _liability(category: str) -> bool:
    return CATEGORIES.get(category, CATEGORIES["other"])[2]


def totals(session: Session, view: str = "all", start: date | None = None, end: date | None = None) -> dict:
    """Net worth, assets and liabilities on every snapshot day of the period."""
    v = _View(session, view, start, end)
    per = [(_sums(rows)[1], all(r.backfilled for r, _ in rows)) for rows in v.by_day().values()]
    names = {"net_worth": "Net worth", "assets": "Assets", "liabilities": "Liabilities"}
    return {**v.head("total"), "backfilled": [b for _, b in per],
            "series": [{"id": k, "label": label, "first_day": _iso(v.first_day), "values": [t[k] for t, _ in per]}
                       for k, label in names.items()]}


def by_category(session: Session, view: str = "all", start: date | None = None, end: date | None = None) -> dict:
    """One series per net worth category. A value is None before the category's first day, 0 after it's empty."""
    v = _View(session, view, start, end)
    per = [(_sums(rows)[0], all(r.backfilled for r, _ in rows)) for rows in v.by_day().values()]
    series = []
    for cid, (label, color, liability) in CATEGORIES.items():
        first = v.first_cat.get(cid)
        if first is None:
            continue
        series.append({"id": cid, "label": label, "color": color, "liability": liability, "first_day": _iso(first),
                       "values": [cats.get(cid, 0.0) if d >= first else None for d, (cats, _) in zip(v.days, per)]})
    return {**v.head("category"), "backfilled": [b for _, b in per], "series": series}


def by_item(session: Session, view: str = "all", start: date | None = None, end: date | None = None) -> dict:
    """One series per item (label and category as last recorded). A value is None on days the item has no row."""
    v = _View(session, view, start, end)
    index = {d: i for i, d in enumerate(v.days)}
    flags = [True] * len(v.days)
    items: dict[tuple[str, str], dict] = {}
    for r, f in v.rows:
        it = items.setdefault((r.kind, r.ref), {"values": [None] * len(v.days)})
        it.update(kind=r.kind, ref=r.ref, label=r.label, category=r.category, asset=r.asset, last_day=r.day.isoformat(),
                  share_pct=round(f * 100, 4))
        it["values"][index[r.day]] = scale(r.value_usd, f)
        flags[index[r.day]] &= r.backfilled
    order = list(CATEGORIES)
    series = [{"id": f"{k}/{rf}", "kind": k, "ref": rf, "label": it["label"], "category": it["category"],
               "asset": it["asset"], "share_pct": it["share_pct"], "first_day": _iso(v.first.get((k, rf))),
               "last_day": it["last_day"], "values": it["values"]} for (k, rf), it in items.items()]
    series.sort(key=lambda x: (order.index(x["category"]) if x["category"] in order else 99,
                               -abs(next((y for y in reversed(x["values"]) if y is not None), 0.0))))
    return {**v.head("item"), "backfilled": flags, "series": series}


def item_series(session: Session, kind: str, ref: str, view: str = "all", start: date | None = None,
                end: date | None = None) -> dict | None:
    """Every recorded day of one item, or None when it has no history (or lies outside the view)."""
    v = _View(session, view, start, end, kind=kind, ref=ref)
    first = v.first.get((kind, ref))
    if first is None:
        return None
    last = session.exec(select(Snapshot).where(Snapshot.kind == kind, Snapshot.ref == ref)
                        .order_by(Snapshot.day.desc()).limit(1)).first()
    f = v.factor(ref)
    return {"view": view, "kind": kind, "ref": ref, "label": last.label, "category": last.category, "asset": last.asset,
            "share_pct": round(f * 100, 4), "first_day": first.isoformat(), "last_day": last.day.isoformat(),
            "points": [{"day": r.day.isoformat(), "quantity": r.quantity, "price": r.price,
                        "value_usd": scale(r.value_usd, f), "full_value_usd": r.value_usd, "backfilled": r.backfilled}
                       for r, _ in v.rows]}


def value_at(session: Session, day: date, view: str = "all", kind: str | None = None, ref: str | None = None) -> dict:
    """What was recorded on the latest snapshot day on or before `day` (all items, or one with kind and ref).
    `snapshot_day` is None when history starts later; compare it with each item's `first_day` to tell a real
    zero from "not recorded yet"."""
    snap = session.exec(select(func.max(Snapshot.day)).where(Snapshot.day <= day)).one()
    v = _View(session, view, snap, snap, kind=kind, ref=ref) if snap else None
    rows = v.rows if v else []
    cats, tot = _sums(rows)
    first = (v.first.get((kind, ref)) if kind is not None and ref is not None else v.first_day) if v else None
    return {
        "view": view, "day": day.isoformat(), "snapshot_day": _iso(snap), "first_day": _iso(first),
        "backfilled": bool(rows) and all(r.backfilled for r, _ in rows),
        "net_worth_usd": tot["net_worth"], "assets_usd": tot["assets"], "liabilities_usd": tot["liabilities"],
        "categories": {c: cats[c] for c in CATEGORIES if c in cats},
        "items": [{"kind": r.kind, "ref": r.ref, "label": r.label, "category": r.category, "asset": r.asset,
                   "quantity": r.quantity, "price": r.price, "value_usd": scale(r.value_usd, f),
                   "full_value_usd": r.value_usd, "backfilled": r.backfilled,
                   "first_day": _iso(v.first.get((r.kind, r.ref)))} for r, f in rows],
    }
