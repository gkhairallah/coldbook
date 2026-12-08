"""BIP84 derivation vectors and change-netting rules.

Vectors are from BIP84 (mnemonic "abandon x11 about"), account m/84'/0'/0'.
"""
import pytest

from app.models import Transaction, TxType, Source
from app.services.sync import InvalidAccount
from app.services.utxo import AccountKey, InvalidKeyError, classify, signed_delta

ZPUB = "zpub6rFR7y4Q2AijBEqTUquhVz398htDFrtymD9xYYfG1m4wAcvPhXNfE3EfH1r1ADqtfSdVCToUG868RvUUkgDKf31mGDtKsAYz2oz2AGutZYs"
# Same key, but with the generic xpub version bytes, the way Ledger Live often shows it.
XPUB = "xpub6CatWdiZiodmUeTDp8LT5or8nmbKNcuyvz7WyksVFkKB4RHwCD3XyuvPEbvqAQY3rAPshWcMLoP2fMFMKHPJ4ZeZXYVUhLv1VMrjPC7PW6V"

RECV_0 = "bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu"
RECV_1 = "bc1qnjg0jd8228aq7egyzacy8cys3knf9xvrerkf9g"
CHANGE_0 = "bc1q8c6fshw2dlwun7ekn9qwf37cu2rn755upcp6el"


@pytest.mark.parametrize("key", [ZPUB, XPUB])
def test_bip84_vectors(key):
    acct = AccountKey.from_string(key)
    assert acct.address(0, 0) == RECV_0
    assert acct.address(0, 1) == RECV_1
    assert acct.address(1, 0) == CHANGE_0


def test_rejects_private_key():
    xprv = "xprv9s21ZrQH143K3QTDL4LXw2F7HEK3wJUD2nW2nRk4stbPy6cq3jPPqjiChkVvvNKmPGJxWUtg6LnF5kejMRNNU3TGtRBeJgk33yuGBxrMPHi"
    with pytest.raises(InvalidKeyError, match="PRIVATE"):
        AccountKey.from_string(xprv)


def test_rejects_wrong_depth():
    root_xpub = "xpub661MyMwAqRbcFtXgS5sYJABqqG9YLmC4Q1Rdap9gSE8NqtwybGhePY2gZ29ESFjqJoCu1Rupje8YtGqsefD265TMg7usUDFdp6W1EGMcet8"
    with pytest.raises(InvalidKeyError, match="depth"):
        AccountKey.from_string(root_xpub)


def test_rejects_garbage():
    with pytest.raises(InvalidKeyError):
        AccountKey.from_string("not-a-key")


# ---- classification -------------------------------------------------------

OURS = {"me_recv", "me_change", "me_recv2"}


def _tx(vin, vout, fee):
    return {
        "txid": "t",
        "fee": fee,
        "vin": [{"prevout": {"scriptpubkey_address": a, "value": v}} for a, v in vin],
        "vout": [{"scriptpubkey_address": a, "value": v} for a, v in vout],
    }


def test_incoming():
    c = classify(_tx([("them", 100_000)], [("me_recv", 60_000), ("them_change", 39_000)], 1_000), OURS)
    assert (c.tx_type, c.amount, c.fee) == (TxType.TRANSFER_IN, 60_000, 0)


def test_outgoing_nets_out_change():
    # Spend 100k: 70k to someone, 29k back to our change address, 1k fee.
    c = classify(_tx([("me_recv", 100_000)], [("them", 70_000), ("me_change", 29_000)], 1_000), OURS)
    assert (c.tx_type, c.amount, c.fee) == (TxType.TRANSFER_OUT, 70_000, 1_000)


def test_self_transfer_only_costs_fee():
    c = classify(_tx([("me_recv", 50_000), ("me_recv2", 50_000)], [("me_change", 99_500)], 500), OURS)
    assert (c.tx_type, c.amount, c.fee) == (TxType.SELF_TRANSFER, 99_500, 500)


def test_shared_inputs_flagged():
    c = classify(_tx([("me_recv", 50_000), ("them", 50_000)], [("me_change", 49_000), ("them", 50_000)], 1_000), OURS)
    assert c.tx_type == TxType.TRANSFER_OUT and c.amount == 1_000 and c.fee == 0
    assert "Shared-input" in c.notes


def test_signed_delta_matches_utxo_math():
    """Summing deltas must equal funded - spent for our addresses."""
    txs = [
        _tx([("them", 200_000)], [("me_recv", 150_000), ("x", 49_000)], 1_000),
        _tx([("me_recv", 150_000)], [("them", 100_000), ("me_change", 49_000)], 1_000),
        _tx([("me_change", 49_000)], [("me_recv2", 48_500)], 500),
    ]
    total = 0
    for tx in txs:
        c = classify(tx, OURS)
        total += signed_delta(Transaction(tx_hash="h", timestamp_utc=None, source=Source.LEDGER,
                                          tx_type=c.tx_type, amount_base=c.amount, fee_base=c.fee))
    assert total == 48_500


# ---- other Ledger account types (BIP86 / BIP49 / BIP44 vectors, "abandon x11 about") ----

@pytest.mark.parametrize("key,script_type,addr", [
    ("xpub6BgBgsespWvERF3LHQu6CnqdvfEvtMcQjYrcRzx53QJjSxarj2afYWcLteoGVky7D3UKDP9QyrLprQ3VCECoY49yfdDEHGCtMMj92pReUsQ",
     "p2tr", "bc1p5cyxnuxmeuwuvkwfem96lqzszd02n6xdcjrs20cac6yqjjwudpxqkedrcr"),
    ("xpub6C6nQwHaWbSrzs5tZ1q7m5R9cPK9eYpNMFesiXsYrgc1P8bvLLAet9JfHjYXKjToD8cBRswJXXbbFpXgwsswVPAZzKMa1jUp2kVkGVUaJa7",
     "p2sh-p2wpkh", "37VucYSaXLCAsxYyAPfbSi9eh4iEcbShgf"),
    ("xpub6BosfCnifzxcFwrSzQiqu2DBVTshkCXacvNsWGYJVVhhawA7d4R5WSWGFNbi8Aw6ZRc1brxMyWMzG3DSSSSoekkudhUd9yLb6qx39T9nMdj",
     "p2pkh", "1LqBGSKuX5yYUonjxT5qGfpUsXKYYWeabA"),
])
def test_other_account_types(key, script_type, addr):
    assert AccountKey.from_string(key, script_type).address(0, 0) == addr


def test_detect_script_finds_taproot():
    from app.services.utxo import detect_script

    key = "xpub6BgBgsespWvERF3LHQu6CnqdvfEvtMcQjYrcRzx53QJjSxarj2afYWcLteoGVky7D3UKDP9QyrLprQ3VCECoY49yfdDEHGCtMMj92pReUsQ"
    used = AccountKey.from_string(key, "p2tr").address(0, 2)

    class Fake:
        def address_stats(self, a):
            return {"chain_stats": {"tx_count": 1 if a == used else 0}, "mempool_stats": {"tx_count": 0}}

    assert detect_script(AccountKey.from_string(key).hd, Fake()) == "p2tr"


def test_parse_key_specs_formats():
    from app.services.sync import parse_key_specs

    specs = parse_key_specs(f"js:2:bitcoin:{XPUB}:, {ZPUB}:native_segwit\n{XPUB}:taproot {XPUB}")
    assert [(s.key, s.script_type) for s in specs] == [
        (XPUB, "p2pkh"), (ZPUB, "p2wpkh"), (XPUB, "p2tr"), (XPUB, None)]
    assert parse_key_specs(XPUB, "p2pkh")[0].script_type == "p2pkh"
    with pytest.raises(InvalidAccount):
        parse_key_specs(f"{XPUB}:bogus")
    assert {s.asset for s in specs} == {"BTC"}


def test_parse_key_specs_other_coins():
    from app.services.sync import parse_key_specs

    eth = "0x" + "ab" * 20
    xrp = "rHb9CJAWyB4rj91VRWn96DkukG4bwdtyTh"
    sol = "So11111111111111111111111111111111111111112"
    specs = parse_key_specs(f"js:2:ethereum:{eth}: js:2:ripple:{xrp}: {sol} js:2:litecoin:{XPUB}:native_segwit")
    assert [(s.asset, s.script_type) for s in specs] == [("ETH", None), ("XRP", None), ("SOL", None), ("LTC", "p2wpkh")]
    with pytest.raises(InvalidAccount, match="not Bitcoin"):
        parse_key_specs(f"js:2:ethereum:{eth}:", asset="BTC")


def test_litecoin_addresses_and_fingerprint():
    btc = AccountKey.from_string(ZPUB, "p2wpkh", "BTC")
    ltc = AccountKey.from_string(ZPUB, "p2wpkh", "LTC")
    assert ltc.address(0, 0).startswith("ltc1q")
    assert AccountKey.from_string(ZPUB, "p2pkh", "LTC").address(0, 0).startswith("L")
    assert btc.fingerprint != ltc.fingerprint
    with pytest.raises(InvalidKeyError):
        AccountKey.from_string(ZPUB, "p2tr", "LTC")  # no Taproot on Litecoin


def test_self_transfer_between_accounts_counts_only_what_left_the_account():
    tx = _tx([("me_recv", 1_000_000)], [("seg_recv", 227_796), ("me_change", 771_535)], 669)
    ours = OURS | {"seg_recv"}
    acct = {"me_recv": "legacy", "me_change": "legacy", "seg_recv": "segwit"}
    c = classify(tx, ours, acct)
    assert c.tx_type.name == "SELF_TRANSFER" and c.amount == 227_796 and c.fee == 669
    # Without account info (or a pure consolidation) it stays the whole amount
    assert classify(tx, ours).amount == 999_331


def test_account_deltas_per_ledger_account():
    import json

    from app.services.utxo import account_deltas

    tx = {"vin": [{"prevout": {"scriptpubkey_address": "a1", "value": 1000}}],
          "vout": [{"scriptpubkey_address": "b1", "value": 600}, {"scriptpubkey_address": "a2", "value": 390},
                   {"scriptpubkey_address": "x", "value": 0}]}
    assert json.loads(account_deltas(tx, {"a1": "A", "a2": "A", "b1": "B"})) == {"A": -610, "B": 600}
    assert account_deltas(tx, None) is None
