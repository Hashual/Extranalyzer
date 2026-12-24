"""Épargne, placement par placement : versé, gain, part du marché, page détaillée, et anciens relevés Kraken comptés en
double. Données fictives."""
from datetime import date
from decimal import Decimal

import pytest

from app.analytics import holdings as h
from app.analytics.periods import Period
from app.classify.savings_target import savings_category_named
from app.sources.kraken.history import FIXED_AT, double_counted
from app.sources.solana import wallets as w
from app.sources.solana.holdings import Position, WalletReading
from app.store.db import connect
from tests.test_tabs_api import H, env, get  # noqa: F401 — `env` est une fixture

TODAY = date(2026, 12, 24)
DECEMBER = Period(date(2026, 12, 1), date(2026, 12, 31))
NOVEMBER = Period(date(2026, 11, 1), date(2026, 11, 30))


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    yield c
    c.close()


def _account(conn, label="C/C", kind="checking"):
    return conn.execute("INSERT INTO accounts(number, label, kind) VALUES (?, ?, ?)", (label, label, kind)).lastrowid


def _transfer(conn, account, day, cents, category, mirror_of=None):
    n = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
    return conn.execute("INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents, source,"
                        " category_id, mirror_of) VALUES (?, ?, ?, ?, 'vir', ?, 'pdf', ?, ?)",
                        (account, f"k{n}", day, f"VIR {n}", cents, category, mirror_of)).lastrowid


def _wallet(conn, provider="kraken", category=None):
    return conn.execute("INSERT INTO wallets(address, label, savings_category_id, created_at, provider) "
                        "VALUES (?, ?, ?, '2026-11-01', ?)", (provider, provider.title(), category, provider)).lastrowid


def _read(conn, wallet, taken_at, *positions):
    """positions : (type, symbole, quantité, centimes)."""
    rows = [Position(kind, Decimal(amount), mint=symbol, symbol=symbol, value_eur_cents=cents)
            for kind, symbol, amount, cents in positions]
    return w.record_reading(conn, wallet, taken_at, WalletReading(rows, sum(p.value_eur_cents for p in rows), 0))


def _place(conn, period, today=TODAY):
    [place] = h.dashboard(conn, period, today)["places"]
    return place


# --- versé, gain et part du marché -------------------------------------------------------------------------------

def _tracked_wallet(conn):
    category, account = savings_category_named(conn, "Kraken"), _account(conn)
    _transfer(conn, account, "2026-10-05", -100_000, category)
    _transfer(conn, account, "2026-12-03", -50_000, category)
    _transfer(conn, account, "2026-12-10", 10_000, category)                      # retrait
    wallet = _wallet(conn, category=category)
    _read(conn, wallet, "2026-11-30T20:00:00+00:00", ("token", "BTC", "1", 90_000))
    _read(conn, wallet, "2026-12-24T08:00:00+00:00", ("token", "BTC", "1.4", 126_000))
    return wallet, category, account


def test_change_is_split_between_deposits_and_market(conn):
    _tracked_wallet(conn)
    place = _place(conn, DECEMBER)
    assert (place["value"], place["deposited"], place["gap"]) == (126_000, 140_000, -14_000)
    assert place["gap_rate"] == -0.1
    assert (place["change"], place["deposited_period"], place["market_change"]) == (36_000, 40_000, -4_000)
    assert place["read_at"] == "2026-12-24T08:00:00+00:00"
    crypto = h.dashboard(conn, DECEMBER, TODAY)["crypto"]
    assert (crypto["gap"], crypto["gap_rate"]) == (-14_000, -0.1)
    assert (crypto["deposited_period"], crypto["market_change"]) == (40_000, -4_000)


def test_market_part_is_unknown_before_tracking(conn):
    _tracked_wallet(conn)
    place = _place(conn, NOVEMBER)                              # pas encore de relevé au 31 octobre
    assert place["change"] is None and place["market_change"] is None
    assert place["deposited_period"] == 0 and place["gap"] == -10_000
    assert place["read_at"] == "2026-11-30T20:00:00+00:00"


def test_no_rate_without_deposit_or_category(conn):
    wallet = _wallet(conn, category=savings_category_named(conn, "Kraken"))
    _read(conn, wallet, "2026-12-01T08:00:00+00:00", ("token", "BTC", "1", 5_000))
    assert _place(conn, DECEMBER)["gap"] == 5_000 and _place(conn, DECEMBER)["gap_rate"] is None
    conn.execute("UPDATE wallets SET savings_category_id = NULL")
    place = _place(conn, DECEMBER)
    assert place["deposited"] is place["deposited_period"] is place["gap_rate"] is place["market_change"] is None


# --- page détaillée ------------------------------------------------------------------------------------------------

def test_place_detail_gives_curve_and_transfers(conn):
    wallet, category, account = _tracked_wallet(conn)
    source = _transfer(conn, account, "2026-12-04", -1_000, category)
    _transfer(conn, _account(conn, "LIVRET", "savings"), "2026-12-04", 1_000, category, mirror_of=source)
    d = h.wallet_detail(conn, wallet, DECEMBER, TODAY)
    assert d["place"]["value"] == 126_000 and d["place"]["deposited"] == 141_000 and d["as_of"] == TODAY
    assert [(o["date"], o["amount"]) for o in d["operations"]] == [
        ("2026-12-10", -10_000), ("2026-12-04", 1_000), ("2026-12-03", 50_000), ("2026-10-05", 100_000)]
    assert d["operations_total"] == 4 and d["operations"][0]["account"] == "C/C"
    points = {p["date"]: (p["value"], p["deposited"]) for p in d["series"]}
    assert min(points) == date(2026, 10, 5) and max(points) == TODAY       # du premier versement à aujourd'hui
    assert points[date(2026, 10, 5)] == (None, 100_000)
    assert points[date(2026, 12, 3)] == (90_000, 150_000) and points[TODAY] == (126_000, 141_000)


def test_place_detail_stops_at_the_end_of_a_past_period(conn):
    wallet, *_ = _tracked_wallet(conn)
    d = h.wallet_detail(conn, wallet, NOVEMBER, TODAY)
    assert d["as_of"] == date(2026, 11, 30) and d["place"]["value"] == 90_000
    assert [o["amount"] for o in d["operations"]] == [100_000] and d["series"][-1]["value"] == 90_000


def test_place_detail_without_reading_nor_category(conn):
    wallet = _wallet(conn)
    d = h.wallet_detail(conn, wallet, DECEMBER, TODAY)
    assert d["series"] == [] and d["operations"] == [] and d["place"]["value"] is None
    assert h.wallet_detail(conn, wallet + 1, DECEMBER, TODAY) is None


def test_place_route(env, monkeypatch):  # noqa: F811
    client, conn, cat, _ = env
    monkeypatch.setattr("app.tabs.epargne._today", lambda: date(2025, 1, 31))
    conn.execute("INSERT INTO wallets(id, address, label, savings_category_id, created_at, provider) "
                 "VALUES (1, 'kraken', 'Kraken fictif', ?, '2025-01-01', 'kraken')", (cat["Épargne/Livret Bleu"],))
    conn.execute("INSERT INTO wallet_snapshots(wallet_id, taken_at, status, total_eur_cents, unpriced_count) "
                 "VALUES (1, '2025-01-31T10:00:00+00:00', 'ok', 80000, 0)")
    conn.commit()
    params = {"start": "2025-01-01", "end": "2025-01-31"}
    d = get(client, "/epargne/place/1", **params)
    assert d["place"]["value"] == "800.00" and d["place"]["deposited"] == "350.00" and d["place"]["gap_rate"] == 1.2857
    assert d["series"][-1] == {"date": "2025-01-31", "value": "800.00", "deposited": "350.00"}
    assert sum(Decimal(o["amount"]) for o in d["operations"]) == Decimal("350.00")
    assert client.get("/api/tabs/epargne/place/99", params=params, headers=H).status_code == 404


# --- anciens relevés Kraken --------------------------------------------------------------------------------------

BEFORE, AFTER = "2026-11-30T20:00:00+00:00", "2026-12-06T22:30:00+00:00"


def _old_and_new(conn, provider="kraken"):
    """TAO entièrement et AVAX en partie comptés deux fois ; ETH réellement réparti entre disponible et placé."""
    wallet = _wallet(conn, provider)
    old = [("stake", "TAO", "2", 20_000), ("token", "TAO", "2", 20_000), ("stake", "AVAX", "10", 10_000),
           ("token", "AVAX", "3", 3_000), ("stake", "ETH", "1", 5_000), ("token", "ETH", "0.5", 2_500)]
    _read(conn, wallet, "2026-11-21T15:00:00+00:00", ("token", "TAO", "2", 18_000))        # pas encore de doublon
    snap = _read(conn, wallet, BEFORE, *old)
    _read(conn, wallet, AFTER, ("stake", "TAO", "2.0001", 22_000), ("stake", "AVAX", "10", 11_000),
          ("stake", "ETH", "1.5", 7_500))
    return wallet, snap


def test_old_kraken_readings_drop_what_was_counted_twice(conn):
    wallet, snap = _old_and_new(conn)
    assert BEFORE < FIXED_AT < AFTER
    assert {s: sum(d.values()) for s, d in double_counted(conn, wallet).items()} == {snap: 23_000}
    november, december = _place(conn, NOVEMBER), _place(conn, DECEMBER)
    assert november["value"] == 37_500                                   # 60 500 enregistrés, dont 23 000 en double
    assert december["value"] == 40_500 and december["change"] == 3_000
    points = {p["date"]: p["crypto"] for p in h.series(conn, date(2026, 11, 21), date(2026, 12, 6))}
    assert points[date(2026, 11, 21)] == 18_000 and points[date(2026, 11, 30)] == 37_500
    parts = {c["name"]: c["value"] for c in h.dashboard(conn, NOVEMBER, TODAY)["crypto_categories"]}
    assert parts == {"TAO": 20_000, "AVAX": 10_000, "ETH": 7_500}
    [shown] = w.overview(conn, date(2026, 11, 30))["wallets"]
    assert shown["total_eur"] == Decimal("375.00") == sum(p["value_eur"] for p in shown["positions"])
    assert [x["total_eur"] for x in shown["history"]] == [Decimal("180.00"), Decimal("375.00"), Decimal("405.00")]


def test_correction_never_writes(conn):
    _old_and_new(conn)
    conn.commit()
    h.dashboard(conn, NOVEMBER, TODAY)
    w.overview(conn)
    assert not conn.in_transaction
    assert conn.execute("SELECT total_eur_cents FROM wallet_snapshots WHERE taken_at = ?", (BEFORE,)).fetchone()[0] == 60_500


def test_nothing_is_dropped_without_proof(conn):
    wallet, _ = _old_and_new(conn, provider="solana")
    assert double_counted(conn, wallet) == {}                            # seul Kraken est concerné
    conn.execute("UPDATE wallets SET provider = 'kraken'")
    conn.execute("DELETE FROM wallet_snapshots WHERE taken_at = ?", (AFTER,))
    assert double_counted(conn, wallet) == {}                            # aucun relevé corrigé auquel se comparer
