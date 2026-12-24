from decimal import Decimal

import pytest

from app.classify.savings_target import savings_category_named
from app.sources.solana import wallets as w
from app.sources.solana.holdings import Position, SOL_MINT, WalletReading
from app.store.db import connect

ADDR = "11111111111111111111111111111112"          # 32 octets : 31 zéros puis 1
ADDR2 = "11111111111111111111111111111113"
MINT = "MintFictif1111111111111111111111111111111"


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    yield c
    c.close()


def _reading(token_cents=5000):
    pos = [Position(kind="sol", amount=Decimal("1.5"), mint="So1", symbol="SOL", price_eur=Decimal("100"),
                    price_source="helius", value_eur_cents=15000),
           Position(kind="token", amount=Decimal("10"), mint=MINT, symbol="TKN", decimals=6,
                    price_eur=Decimal("5"), price_source="helius", value_eur_cents=token_cents),
           Position(kind="stake", amount=Decimal("2"), stake_account="Stk", vote_account="Vote",
                    stake_state="active", value_eur_cents=None)]
    return WalletReading(positions=pos, total_eur_cents=15000 + token_cents, unpriced_count=1)


def _cat_name(conn, cat_id):
    return conn.execute("SELECT name FROM categories WHERE id = ?", (cat_id,)).fetchone()[0]


def test_clean_address():
    assert w.clean_address(f"  {ADDR} \n") == ADDR
    for bad in ("0x52908400098527886E0F7030069857D2E4169EE7", "1" * 20, "0OIl" + "1" * 28, ""):
        with pytest.raises(w.WalletError, match="adresse Solana invalide"):
            w.clean_address(bad)


def test_add_creates_savings_category(conn):
    a = w.add_wallet(conn, "Principal", ADDR, "2026-01-01")
    b = w.add_wallet(conn, "principal", ADDR2, "2026-01-01")
    cats = [conn.execute("SELECT savings_category_id FROM wallets WHERE id = ?", (i,)).fetchone()[0] for i in (a, b)]
    assert cats[0] == cats[1] is not None
    parent = conn.execute("SELECT p.name FROM categories c JOIN categories p ON p.id = c.parent_id WHERE c.id = ?",
                          (cats[0],)).fetchone()[0]
    assert parent == "Épargne" and _cat_name(conn, cats[0]) == "Principal"
    with pytest.raises(w.WalletError):
        w.add_wallet(conn, "   ", "x", "2026-01-01")
    with pytest.raises(w.WalletError):
        w.add_wallet(conn, "x" * 61, ADDR, "2026-01-01")


def test_add_duplicate(conn):
    w.add_wallet(conn, "A", ADDR, "2026-01-01")
    with pytest.raises(w.DuplicateWallet, match="adresse déjà suivie"):
        w.add_wallet(conn, "B", f" {ADDR} ", "2026-01-01")


def test_rename_renames_category_when_unchanged(conn):
    wid = w.add_wallet(conn, "Principal", ADDR, "t")
    cat = conn.execute("SELECT savings_category_id FROM wallets").fetchone()[0]
    w.rename_wallet(conn, wid, "Ledger")
    assert _cat_name(conn, cat) == "Ledger"
    conn.execute("UPDATE categories SET name = 'Perso' WHERE id = ?", (cat,))
    w.rename_wallet(conn, wid, "Autre")
    assert _cat_name(conn, cat) == "Perso"
    assert conn.execute("SELECT label FROM wallets").fetchone()[0] == "Autre"


def test_rename_with_sibling_conflict(conn):
    w.add_wallet(conn, "Un", ADDR, "t")
    wid = w.add_wallet(conn, "Deux", ADDR2, "t")
    w.rename_wallet(conn, wid, "un")
    assert conn.execute("SELECT label FROM wallets WHERE id = ?", (wid,)).fetchone()[0] == "un"
    assert _cat_name(conn, conn.execute("SELECT savings_category_id FROM wallets WHERE id = ?",
                                        (wid,)).fetchone()[0]) == "Deux"


def _tx(conn, key, account, cents, cat, mirror_of=None):
    return conn.execute("INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents,"
                        " category_id, mirror_of) VALUES (?,?,?,?,?,?,?,?)",
                        (account, key, "2026-01-02", "L", "L", cents, cat, mirror_of)).lastrowid


def _accounts(conn):
    return [conn.execute("INSERT INTO accounts(number, label, kind) VALUES (?,?,?)", (n, n, k)).lastrowid
            for n, k in (("1", "checking"), ("2", "savings"))]


def test_remove_keeps_category_and_transactions(conn):
    wid = w.add_wallet(conn, "Principal", ADDR, "t")
    cat = conn.execute("SELECT savings_category_id FROM wallets").fetchone()[0]
    acc = _accounts(conn)[0]
    _tx(conn, "k1", acc, -10000, cat)
    w.record_reading(conn, wid, "2026-01-02", _reading())
    w.remove_wallet(conn, wid)
    assert conn.execute("SELECT COUNT(*) FROM wallets").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM wallet_snapshots").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM wallet_positions").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM categories WHERE id = ?", (cat,)).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 1


def test_net_deposited(conn):
    w.add_wallet(conn, "Principal", ADDR, "t")
    cat = conn.execute("SELECT savings_category_id FROM wallets").fetchone()[0]
    chk, liv = _accounts(conn)
    first = _tx(conn, "k1", chk, -10000, cat)
    _tx(conn, "k2", liv, -5000, cat)
    _tx(conn, "k3", chk, 3000, cat)
    _tx(conn, "k4", liv, 10000, cat, mirror_of=first)
    wal = w.overview(conn)["wallets"][0]
    assert (wal["deposits"], wal["withdrawals"], wal["net_deposited"]) == (
        Decimal("150"), Decimal("30"), Decimal("120"))


def test_net_deposited_without_category(conn):
    wid = w.add_wallet(conn, "Principal", ADDR, "t")
    conn.execute("UPDATE wallets SET savings_category_id = NULL WHERE id = ?", (wid,))
    wal = w.overview(conn)["wallets"][0]
    assert wal["net_deposited"] == wal["deposits"] == wal["withdrawals"] == 0
    assert wal["category_name"] is None


def test_error_keeps_last_ok(conn):
    wid = w.add_wallet(conn, "Principal", ADDR, "t")
    w.record_reading(conn, wid, "2026-01-02T10:00", _reading())
    w.record_error(conn, wid, "2026-01-02T11:00", "x" * 500)
    wal = w.overview(conn)["wallets"][0]
    assert len(wal["last_error"]) == 200
    assert wal["total_eur"] == Decimal("200.00")
    assert len(wal["positions"]) == 3
    assert wal["unpriced_count"] == 1
    assert [h["taken_at"] for h in wal["history"]] == ["2026-01-02T10:00"]
    w.record_reading(conn, wid, "2026-01-02T12:00", _reading())
    assert w.overview(conn)["wallets"][0]["last_error"] is None


def test_overview_recomputes_with_hidden_mints(conn):
    wid = w.add_wallet(conn, "Principal", ADDR, "t")
    w.record_reading(conn, wid, "2026-01-02T10:00", _reading())
    w.set_validator_label(conn, "Vote", "Mon validateur")
    assert w.overview(conn)["total_eur"] == Decimal("200.00")
    w.hide_mint(conn, MINT, True)
    assert w.hidden_mints(conn) == frozenset({MINT})
    ov = w.overview(conn)
    wal = ov["wallets"][0]
    assert ov["total_eur"] == wal["total_eur"] == Decimal("150.00")
    assert wal["history"][0]["total_eur"] == Decimal("200.00")
    assert {p["mint"]: p["hidden"] for p in wal["positions"] if p["mint"]}[MINT] is True
    assert [p["validator_label"] for p in wal["positions"] if p["kind"] == "stake"] == ["Mon validateur"]
    assert ov["validators"] == {"Vote": "Mon validateur"} and ov["hidden_mints"] == [MINT]
    assert ov["last_refresh"] == "2026-01-02T10:00"
    w.hide_mint(conn, MINT, False)
    w.set_validator_label(conn, "Vote", "")
    assert w.overview(conn)["total_eur"] == Decimal("200.00") and w.overview(conn)["validators"] == {}


def test_savings_category_named_idempotent(conn):
    assert savings_category_named(conn, "Ledger") == savings_category_named(conn, "LEDGER")


def test_hiding_wsol_mint_does_not_hide_native_sol(conn):
    wid = w.add_wallet(conn, "Principal", ADDR, "t")
    base = _reading().positions
    sol = Position(kind="sol", amount=Decimal("1.5"), mint=SOL_MINT, symbol="SOL", price_eur=Decimal("100"),
                   price_source="helius", value_eur_cents=15000)
    wsol = Position(kind="token", amount=Decimal("1"), mint=SOL_MINT, symbol="SOL", decimals=9,
                    price_eur=Decimal("100"), price_source="helius", value_eur_cents=10000)
    w.record_reading(conn, wid, "2026-01-02T10:00", WalletReading([sol, wsol, base[2]], 25000, 1))
    w.hide_mint(conn, SOL_MINT, True)
    wal = w.overview(conn)["wallets"][0]
    assert wal["total_eur"] == Decimal("150.00")
    assert {p["kind"]: p["hidden"] for p in wal["positions"]} == {"sol": False, "token": True, "stake": False}


def test_never_read_wallet_has_unknown_total(conn):
    a = w.add_wallet(conn, "Lu", ADDR, "t")
    b = w.add_wallet(conn, "Jamais lu", ADDR2, "t")
    ov = w.overview(conn)
    assert ov["wallets"][1]["total_eur"] is None and ov["unread_count"] == 2
    w.record_reading(conn, a, "2026-01-02T10:00", _reading())
    ov = w.overview(conn)
    assert ov["wallets"][0]["total_eur"] == Decimal("200.00") and ov["wallets"][1]["total_eur"] is None
    assert ov["total_eur"] == Decimal("200.00") and ov["unread_count"] == 1
    w.record_error(conn, b, "t2", "429")
    assert w.overview(conn)["wallets"][1]["total_eur"] is None


def test_label_follows_category_name_rules(conn):
    wid = w.add_wallet(conn, "  Mon   Ledger ", ADDR, "t")
    assert conn.execute("SELECT label FROM wallets WHERE id = ?", (wid,)).fetchone()[0] == "Mon Ledger"
    for bad in ("Mon" + chr(0) + "Ledger", "a" + chr(0x200b) + "b", "x" * 61, "   "):
        with pytest.raises(w.WalletError):
            w.rename_wallet(conn, wid, bad)


# --- purge des relevés -----------------------------------------------------------------------------------------

def _snapshots(conn, wid):
    return [t for (t,) in conn.execute("SELECT taken_at FROM wallet_snapshots WHERE wallet_id = ? ORDER BY taken_at",
                                       (wid,))]


def _at(day, hour):
    return f"2026-01-{day:02d}T{hour:02d}:00:00+00:00"


def test_past_days_keep_only_their_last_reading(conn):
    from datetime import date

    from app.analytics.holdings import series, wallet_value
    a, b = w.add_wallet(conn, "A", ADDR, "t"), w.add_wallet(conn, "B", ADDR2, "t")
    for day in (2, 3):
        for hour, cents in ((8, 1000), (12, 2000), (20, 3000 + day)):
            w.record_reading(conn, a, _at(day, hour), _reading(cents))
            w.record_reading(conn, b, _at(day, hour), _reading(cents))
    # le jour en cours (le 3) n'est pas touché ; la veille ne garde que son dernier relevé
    assert _snapshots(conn, a) == [_at(2, 20), _at(3, 8), _at(3, 12), _at(3, 20)]
    before = series(conn, date(2026, 1, 1), date(2026, 1, 4)), w.overview(conn)
    w.record_error(conn, b, _at(4, 8), "panne")              # une erreur ne déclenche pas la purge
    w.record_reading(conn, a, _at(4, 8), _reading(9000))
    assert _snapshots(conn, a) == [_at(2, 20), _at(3, 20), _at(4, 8)]
    assert _snapshots(conn, b) == [_at(2, 20), _at(3, 8), _at(3, 12), _at(3, 20), _at(4, 8)]
    assert [wallet_value(conn, a, date(2026, 1, d)) for d in (1, 2, 3, 4)] == [None, 18002, 18003, 24000]
    assert series(conn, date(2026, 1, 1), date(2026, 1, 3)) == before[0][:3]
    orphans = conn.execute("SELECT COUNT(*) FROM wallet_positions WHERE snapshot_id NOT IN "
                           "(SELECT id FROM wallet_snapshots)").fetchone()[0]
    assert orphans == 0 and len(w.overview(conn)["wallets"][0]["positions"]) == 3


def test_purge_keeps_the_last_usable_reading(conn):
    """Un relevé sans total ne sert à aucune courbe : il ne fait jamais supprimer le dernier relevé utilisable."""
    wid = w.add_wallet(conn, "A", ADDR, "t")
    w.record_reading(conn, wid, _at(2, 8), _reading())
    conn.execute("INSERT INTO wallet_snapshots(wallet_id, taken_at, status, total_eur_cents) VALUES (?, ?, 'ok', NULL)",
                 (wid, _at(2, 20)))
    w.record_reading(conn, wid, _at(3, 8), _reading())
    assert _at(2, 8) in _snapshots(conn, wid)


def test_old_errors_are_purged(conn):
    wid = w.add_wallet(conn, "A", ADDR, "t")
    w.record_error(conn, wid, "2025-11-30T08:00:00+00:00", "vieille panne")
    w.record_error(conn, wid, "2025-12-20T08:00:00+00:00", "panne récente")
    w.record_reading(conn, wid, _at(5, 8), _reading())
    assert _snapshots(conn, wid) == ["2025-12-20T08:00:00+00:00", _at(5, 8)]


def test_history_is_bounded(conn):
    """Tous les relevés de plusieurs années n'ont rien à faire dans la réponse de l'onglet Connexions."""
    wid = w.add_wallet(conn, "A", ADDR, "t")
    conn.executemany("INSERT INTO wallet_snapshots(wallet_id, taken_at, status, total_eur_cents) "
                     "VALUES (?, ?, 'ok', ?)",
                     [(wid, f"2025-{m:02d}-{d:02d}T08:00:00+00:00", m * 100 + d) for m in range(1, 13)
                      for d in range(1, 29)])
    history = w.overview(conn)["wallets"][0]["history"]
    assert len(history) == w.HISTORY_MAX
    assert history[-1] == {"taken_at": "2025-12-28T08:00:00+00:00", "total_eur": Decimal("12.28")}
    assert [h["taken_at"] for h in history] == sorted(h["taken_at"] for h in history)


def test_rename_gives_a_category_back_to_a_detached_wallet(conn):
    """Catégorie supprimée avant que la suppression ne déplace le lien : « versé » restait inconnu pour toujours."""
    wid = w.add_wallet(conn, "Principal", ADDR, "t")
    conn.execute("DELETE FROM categories WHERE id = (SELECT savings_category_id FROM wallets)")
    assert conn.execute("SELECT savings_category_id FROM wallets").fetchone()[0] is None
    w.rename_wallet(conn, wid, "Ledger")
    assert _cat_name(conn, conn.execute("SELECT savings_category_id FROM wallets").fetchone()[0]) == "Ledger"


def test_rename_never_shares_the_category_of_another_wallet(conn):
    w.add_wallet(conn, "Un", ADDR, "t")
    wid = w.add_wallet(conn, "Deux", ADDR2, "t")
    conn.execute("UPDATE wallets SET savings_category_id = NULL WHERE id = ?", (wid,))
    w.rename_wallet(conn, wid, "Un")                     # chaque versement serait compté deux fois
    assert conn.execute("SELECT savings_category_id FROM wallets WHERE id = ?", (wid,)).fetchone()[0] is None
