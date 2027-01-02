import re
import sqlite3
from decimal import Decimal
from pathlib import Path

import pytest

from app.importer.amounts import from_cents, to_cents
from app.store.db import SCHEMA_VERSION, connect
from app.store.repo import account_kind_from_label, upsert_account


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    yield c
    c.close()


def test_connect_twice_keeps_user_version(tmp_path):
    path = tmp_path / "t.db"
    c1 = connect(path)
    assert c1.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    c1.close()
    c2 = connect(path)
    assert c2.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c2.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert c2.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    c2.close()


def test_upsert_account_is_idempotent(conn):
    a = upsert_account(conn, "00000000001", "COMPTE TEST")
    b = upsert_account(conn, "00000000001", "COMPTE TEST")
    assert a == b
    assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 1


@pytest.mark.parametrize(
    "label,kind",
    [
        ("LIVRET BLEU", "savings"),
        ("COMPTE EPARGNE", "savings"),
        ("Épargne logement", "savings"),
        ("COMPTE COURANT", "checking"),
    ],
)
def test_account_kind_from_label(label, kind):
    assert account_kind_from_label(label) == kind


def test_upsert_account_sets_kind(conn):
    acc = upsert_account(conn, "00000000002", "LIVRET BLEU")
    assert conn.execute("SELECT kind FROM accounts WHERE id=?", (acc,)).fetchone()[0] == "savings"


def test_amount_roundtrip_exact(conn):
    acc = upsert_account(conn, "00000000001", "COMPTE TEST")
    conn.execute(
        "INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents)"
        " VALUES (?, 'k1', '2025-01-05', 'OP', 'op', ?)",
        (acc, to_cents(Decimal("-1234.56"))),
    )
    cents = conn.execute("SELECT amount_cents FROM transactions WHERE tx_key='k1'").fetchone()[0]
    assert cents == -123456
    assert from_cents(cents) == Decimal("-1234.56")


def test_upsert_account_does_not_commit(tmp_path):
    path = tmp_path / "t.db"
    c = connect(path)
    upsert_account(c, "00000000009", "COMPTE TEST")
    c.rollback()
    assert c.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0
    c.close()


def test_future_schema_version_rejected(tmp_path):
    path = tmp_path / "t.db"
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA user_version = 99")
    raw.close()
    with pytest.raises(RuntimeError):
        connect(path)


def test_bad_account_kind_rejected(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO accounts(number, label, kind) VALUES ('1', 'X', 'bogus')")


def test_orphan_foreign_key_rejected(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents)"
            " VALUES (999, 'k', '2025-01-05', 'OP', 'op', 100)"
        )


def test_duplicate_root_category_rejected(conn):
    conn.execute("INSERT INTO categories(name, parent_id, kind) VALUES ('Courses', NULL, 'expense')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO categories(name, parent_id, kind) VALUES ('Courses', NULL, 'expense')")


def test_connect_waits_on_busy_database(tmp_path):
    c = connect(tmp_path / "t.db")
    assert c.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
    c.close()


def _as_v16(schema: str) -> str:
    """Schéma courant ramené à la version 16 (sans mois de prise en compte)."""
    v16 = re.sub(r"-- v17 :.*?-- fin v17\n\n?", "", schema, flags=re.S).replace("user_version = 17", "user_version = 16")
    assert "month_overrides" not in v16 and "user_version = 16" in v16
    return v16


def _as_v15(schema: str) -> str:
    """Schéma courant ramené à la version 15 (sans historique Kraken importé)."""
    v15 = re.sub(r"-- v16 :.*?-- fin v16\n\n?", "", _as_v16(schema), flags=re.S).replace("user_version = 16", "user_version = 15")
    assert "kraken_ledger" not in v15 and "user_version = 15" in v15
    return v15


def test_migrate_15_to_16_adds_kraken_ledger(tmp_path):
    from importlib import resources
    schema = resources.files("app.store").joinpath("schema.sql").read_text(encoding="utf-8")
    raw = sqlite3.connect(tmp_path / "v15.db")
    raw.executescript(_as_v15(schema))
    raw.execute("INSERT INTO wallets(id, address, label, created_at, provider) VALUES (2, 'kraken', 'Kraken', 'x', 'kraken')")
    raw.commit()
    raw.close()
    c = connect(tmp_path / "v15.db")
    fresh = connect(tmp_path / "neuf.db")
    columns = "SELECT name, type, \"notnull\", pk FROM pragma_table_info('kraken_ledger')"
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute(columns).fetchall() == fresh.execute(columns).fetchall() != []
    c.execute("INSERT INTO kraken_ledger(wallet_id, txid, refid, at, type, subtype, asset, amount, fee) "
              "VALUES (2, 'L1', 'R1', 'x', 'deposit', '', 'ZEUR', '10', '0')")
    c.execute("DELETE FROM wallets WHERE id = 2")                     # retirer le compte efface son historique
    assert c.execute("SELECT COUNT(*) FROM kraken_ledger").fetchone()[0] == 0
    c.close()
    fresh.close()


def _as_v14(schema: str) -> str:
    """Schéma courant ramené à la version 14 (sans suivi de la déclaration de revenus)."""
    v14 = re.sub(r"-- v15 :.*?-- fin v15\n\n?", "", _as_v15(schema), flags=re.S).replace("user_version = 15", "user_version = 14")
    assert "tax_marks" not in v14 and "user_version = 14" in v14
    return v14


def test_migrate_14_to_15_adds_tax_marks(tmp_path):
    from importlib import resources
    schema = resources.files("app.store").joinpath("schema.sql").read_text(encoding="utf-8")
    raw = sqlite3.connect(tmp_path / "v14.db")
    raw.executescript(_as_v14(schema))
    raw.execute("INSERT INTO accounts(id, number, label, kind) VALUES (1, 'A1', 'Courant fictif', 'checking')")
    raw.commit()
    raw.close()
    c = connect(tmp_path / "v14.db")
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("SELECT label FROM accounts").fetchall() == [("Courant fictif",)]
    c.execute("INSERT INTO tax_marks(income_year, topic, answer, status, updated_at) VALUES (2026, 'pea', 'no', 'done', 'x')")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO tax_marks(income_year, topic, status, updated_at) VALUES (2026, 'dons', 'autre', 'x')")
    with pytest.raises(sqlite3.IntegrityError):                       # une seule ligne par année et par fiche
        c.execute("INSERT INTO tax_marks(income_year, topic, status, updated_at) VALUES (2026, 'pea', NULL, 'x')")
    c.close()


def _as_v13(schema: str) -> str:
    """Schéma courant ramené à la version 13 (sans Trade Republic)."""
    v13 = re.sub(r"-- v14 :.*?-- fin v14\n\n?", "", _as_v14(schema), flags=re.S).replace("user_version = 14", "user_version = 13")
    assert "traderepublic" not in v13 and "user_version = 13" in v13
    return v13


def test_migrate_13_to_14_keeps_wallets_snapshots_and_positions(tmp_path):
    from importlib import resources
    schema = resources.files("app.store").joinpath("schema.sql").read_text(encoding="utf-8")
    raw = sqlite3.connect(tmp_path / "v13.db")
    raw.executescript(_as_v13(schema))
    raw.execute("INSERT INTO wallets(id, address, label, created_at, provider) VALUES (7, 'k', 'Kraken', 'x', 'kraken')")
    raw.execute("INSERT INTO wallet_snapshots(id, wallet_id, taken_at, status, total_eur_cents) VALUES (5, 7, 't', 'ok', 100)")
    raw.execute("INSERT INTO wallet_positions(id, snapshot_id, kind, symbol, amount) VALUES (3, 5, 'token', 'BTC', '1')")
    raw.commit()
    before_w = raw.execute("SELECT * FROM wallets").fetchall()
    before_s = raw.execute("SELECT * FROM wallet_snapshots").fetchall()
    before_p = raw.execute("SELECT * FROM wallet_positions").fetchall()
    raw.close()
    c = connect(tmp_path / "v13.db")
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("SELECT * FROM wallets").fetchall() == before_w
    assert c.execute("SELECT * FROM wallet_snapshots").fetchall() == before_s
    assert c.execute("SELECT * FROM wallet_positions").fetchall() == before_p
    assert c.execute("PRAGMA foreign_key_check").fetchall() == []
    assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert [r[2] for r in c.execute("PRAGMA foreign_key_list(wallet_snapshots)")] == ["wallets"]
    assert [r[2] for r in c.execute("PRAGMA foreign_key_list(wallet_positions)")] == ["wallet_snapshots"]
    index_names = {r[1] for r in c.execute("SELECT * FROM sqlite_master WHERE type='index'")}
    assert {"idx_wallet_snapshots_wallet", "idx_wallet_positions_snapshot"} <= index_names
    c.execute("INSERT INTO wallets(address, label, created_at, provider) VALUES ('traderepublic:pea', 'PEA', 'x', 'traderepublic')")
    c.execute("INSERT INTO wallet_positions(snapshot_id, kind, amount) VALUES (5, 'security', '2')")
    c.execute("INSERT INTO wallet_positions(snapshot_id, kind, amount) VALUES (5, 'cash', '2')")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO wallets(address, label, created_at, provider) VALUES ('z', 'Z', 'x', 'autre')")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO wallet_positions(snapshot_id, kind, amount) VALUES (5, 'autre', '2')")
    c.commit()
    c.execute("DELETE FROM wallets WHERE id = 7")        # cascade vers relevés puis positions
    assert c.execute("SELECT COUNT(*) FROM wallet_snapshots").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM wallet_positions").fetchone()[0] == 0
    c.close()


def _v13_db(tmp_path, name):
    from importlib import resources
    schema = resources.files("app.store").joinpath("schema.sql").read_text(encoding="utf-8")
    path = tmp_path / name
    raw = sqlite3.connect(path)
    raw.executescript(_as_v13(schema))
    return raw, path


def test_migrate_13_to_14_ignores_orphan_in_unrelated_table(tmp_path):
    raw, path = _v13_db(tmp_path, "o.db")
    raw.execute("INSERT INTO budget_targets VALUES (999, '2025-01', 100, 'x')")
    raw.commit()
    raw.close()
    c = connect(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    c.close()


def test_migrate_13_to_14_refuses_orphan_position_and_rolls_back(tmp_path):
    raw, path = _v13_db(tmp_path, "p.db")
    raw.execute("INSERT INTO wallets(id, address, label, created_at) VALUES (1, 'a', 'A', 'x')")
    raw.execute("INSERT INTO wallet_positions(id, snapshot_id, kind, amount) VALUES (4, 99, 'sol', '1')")
    raw.commit()
    raw.close()
    with pytest.raises(RuntimeError, match="orpheline"):
        connect(path)
    raw = sqlite3.connect(path)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 13
    assert raw.execute("SELECT COUNT(*) FROM wallets").fetchone()[0] == 1
    assert raw.execute("SELECT id FROM wallet_positions").fetchall() == [(4,)]
    raw.execute("DELETE FROM wallet_positions")
    raw.commit()
    raw.close()
    c = connect(path)       # la base réparée migre, clés étrangères rétablies
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    c.close()


def test_fresh_schema_accepts_traderepublic(conn):
    conn.execute("INSERT INTO wallets(address, label, created_at, provider) VALUES ('traderepublic:cto', 'CTO', 'x', 'traderepublic')")
    wid = conn.execute("SELECT id FROM wallets").fetchone()[0]
    sid = conn.execute("INSERT INTO wallet_snapshots(wallet_id, taken_at, status) VALUES (?, 't', 'ok')", (wid,)).lastrowid
    conn.execute("INSERT INTO wallet_positions(snapshot_id, kind, amount) VALUES (?, 'security', '1')", (sid,))
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def _as_v12(schema: str) -> str:
    """Schéma courant ramené à la version 12 (sans les objectifs de budget)."""
    v12 = re.sub(r"-- v13 :.*?-- fin v13\n\n?", "", _as_v13(schema), flags=re.S).replace("user_version = 13", "user_version = 12")
    assert "budget_targets" not in v12 and "user_version = 12" in v12
    return v12


def test_migrate_12_to_13(tmp_path):
    from importlib import resources
    schema = resources.files("app.store").joinpath("schema.sql").read_text(encoding="utf-8")
    raw = sqlite3.connect(tmp_path / "v12.db")
    raw.executescript(_as_v12(schema))
    raw.close()
    c = connect(tmp_path / "v12.db")
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    cid = c.execute("INSERT INTO categories(name, kind) VALUES ('X', 'expense')").lastrowid
    c.execute("INSERT INTO budget_targets VALUES (?, '2025-01', 1000, 'x')", (cid,))
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO budget_targets VALUES (?, '2025-02', -1, 'x')", (cid,))
    c.execute("DELETE FROM categories WHERE id = ?", (cid,))      # cascade : les objectifs suivent
    assert c.execute("SELECT COUNT(*) FROM budget_targets").fetchone()[0] == 0
    c.close()


def _as_v11(schema: str) -> str:
    """Schéma courant ramené à la version 11 (sans les comptes Kraken)."""
    v11 = re.sub(r"-- v12 :.*?-- fin v12\n\n?", "", _as_v12(schema), flags=re.S).replace("user_version = 12", "user_version = 11")
    assert "ADD COLUMN provider" not in v11 and "user_version = 11" in v11
    return v11


def test_migrate_11_to_12(tmp_path):
    from importlib import resources
    schema = resources.files("app.store").joinpath("schema.sql").read_text(encoding="utf-8")
    raw = sqlite3.connect(tmp_path / "v11.db")
    raw.executescript(_as_v11(schema))
    raw.execute("INSERT INTO wallets(address, label, created_at) VALUES ('a', 'A', 'x')")
    raw.commit()
    raw.close()
    c = connect(tmp_path / "v11.db")
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("SELECT provider FROM wallets").fetchone()[0] == "solana"
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO wallets(address, label, created_at, provider) VALUES ('b', 'B', 'x', 'autre')")
    c.close()


def _as_v10(schema: str) -> str:
    """Schéma courant ramené à la version 10 (sans les tickets supprimés)."""
    v10 = re.sub(r"-- v11 :.*?-- fin v11\n\n?", "", _as_v11(schema), flags=re.S).replace("user_version = 11", "user_version = 10")
    assert "receipt_tombstones" not in v10 and "user_version = 10" in v10
    return v10


def test_migrate_10_to_11(tmp_path):
    from importlib import resources
    schema = resources.files("app.store").joinpath("schema.sql").read_text(encoding="utf-8")
    raw = sqlite3.connect(tmp_path / "v10.db")
    raw.executescript(_as_v10(schema))
    raw.close()
    c = connect(tmp_path / "v10.db")
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    c.execute("INSERT INTO receipt_tombstones(key, kind, origin_sha, deleted_at) VALUES ('k', 'sha256', 'k', 'x')")
    c.close()


def _as_v9(schema: str) -> str:
    """Schéma courant ramené à la version 9 (sans les regroupements de cryptos)."""
    v9 = re.sub(r"-- v10 :.*?-- fin v10\n\n?", "", _as_v10(schema), flags=re.S).replace("user_version = 10", "user_version = 9")
    assert "crypto_groups" not in v9 and "user_version = 9" in v9
    return v9


def test_migrate_9_to_10(tmp_path):
    from importlib import resources
    schema = resources.files("app.store").joinpath("schema.sql").read_text(encoding="utf-8")
    raw = sqlite3.connect(tmp_path / "v9.db")
    raw.executescript(_as_v9(schema))
    raw.close()
    c = connect(tmp_path / "v9.db")
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("SELECT name FROM sqlite_master WHERE name = 'crypto_groups'").fetchone() is not None
    c.close()


def _as_v8(schema: str) -> str:
    """Schéma courant ramené à la version 8 (sans les soldes saisis à la main)."""
    v8 = re.sub(r"-- v9 :.*?-- fin v9\n\n?", "", _as_v9(schema), flags=re.S).replace("user_version = 9", "user_version = 8")
    assert "balance_overrides" not in v8 and "user_version = 8" in v8
    return v8


def test_migrate_8_to_9(tmp_path):
    from importlib import resources
    schema = resources.files("app.store").joinpath("schema.sql").read_text(encoding="utf-8")
    raw = sqlite3.connect(tmp_path / "v8.db")
    raw.executescript(_as_v8(schema))
    raw.close()
    c = connect(tmp_path / "v8.db")
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("SELECT name FROM sqlite_master WHERE name = 'balance_overrides'").fetchone() is not None
    c.close()


def _as_v7(schema: str) -> str:
    """Schéma courant ramené à la version 7 (sans le bloc des tickets de caisse)."""
    v7 = re.sub(r"-- v8 :.*?-- fin v8\n\n?", "", _as_v8(schema), flags=re.S).replace("user_version = 8", "user_version = 7")
    assert "receipts" not in v7 and "user_version = 7" in v7
    return v7


def _as_v6(schema: str) -> str:
    """Schéma courant ramené à la version 6 (sans les portefeuilles Solana)."""
    v6 = re.sub(r"-- Portefeuilles Solana \(v7\).*?-- fin v7\n\n", "", _as_v7(schema), flags=re.S)
    v6 = v6.replace("user_version = 7", "user_version = 6")
    assert "wallets" not in v6 and "user_version = 6" in v6
    return v6


def _as_v5(schema: str) -> str:
    """Schéma courant ramené à la version 5 (sans les sources externes)."""
    v5 = re.sub(r"-- Sources externes \(v6\).*?-- fin v6\n\n", "", _as_v6(schema), flags=re.S)
    v5 = v5.replace("suggestion_support INTEGER NULL,\n    source TEXT NOT NULL DEFAULT 'pdf'\n",
                    "suggestion_support INTEGER NULL\n").replace("user_version = 6", "user_version = 5")
    assert "bank_links" not in v5 and v5.count("source TEXT") == 1 and "user_version = 5" in v5
    return v5


def _as_v4(schema: str) -> str:
    """Schéma courant ramené à la version 4 (sans la table seed_dismissed)."""
    schema = _as_v5(schema)
    v4 = re.sub(r"-- Catégories du seed.*?\);\n\n", "", schema, flags=re.S).replace("user_version = 5", "user_version = 4")
    assert "seed_dismissed" not in v4 and "user_version = 4" in v4
    return v4


def _strip_v3_columns(schema: str) -> str:
    schema = _as_v4(schema)
    stripped = re.sub(r",\n    classified_by .*?suggestion_support INTEGER NULL\n", "\n", schema, flags=re.S)
    assert "classified_by" not in stripped
    return stripped


def _v1_schema() -> str:
    from importlib import resources
    schema = resources.files("app.store").joinpath("schema.sql").read_text(encoding="utf-8")
    v1 = _strip_v3_columns(schema).replace(",\n    message TEXT\n", "\n").replace("user_version = 4", "user_version = 1")
    assert "message" not in v1 and "user_version = 1" in v1
    return v1


def test_new_database_has_section_message(tmp_path):
    c = connect(tmp_path / "t.db")
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert "message" in [r[1] for r in c.execute("PRAGMA table_info(sections)")]
    c.close()


def test_migration_from_v1_adds_section_message(tmp_path):
    path = tmp_path / "t.db"
    raw = sqlite3.connect(path)
    raw.executescript(_v1_schema())
    raw.execute("INSERT INTO accounts(id, number, label, kind) VALUES (1, 'A1', 'CC', 'checking')")
    raw.execute("INSERT INTO documents(id, sha256, stored_path, parser, imported_at) "
                "VALUES (1, 's', 's.pdf', 'p', '2025-01-01')")
    raw.execute("INSERT INTO sections(document_id, account_id, statement_date, gap_cents, status, content_hash) "
                "VALUES (1, 1, '2025-01-31', 0, 'ok', 'h')")
    raw.commit()
    raw.close()
    c = connect(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("SELECT status, message FROM sections").fetchall() == [("ok", None)]
    c.close()
    c = connect(path)       # deuxième ouverture : rien à migrer
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    c.close()


def test_move_manual_overrides_never_overwrites(tmp_path):
    from app.store import repo
    c = connect(tmp_path / "m.db")
    cats = [c.execute("INSERT INTO categories(name, kind) VALUES (?, 'expense')", (n,)).lastrowid for n in "abcd"]
    for key, cat in zip(["k1", "k2", "k3", "k4"], cats):
        c.execute("INSERT INTO manual_overrides(tx_key, category_id) VALUES (?, ?)", (key, cat))
    # k1 → k4 (occupé), k2 → k1 (k1 reste en place), k3 → n (libre)
    assert repo.move_manual_overrides(c, {"k1": "k4", "k2": "k1", "k3": "n"}) == 2
    assert dict(c.execute("SELECT tx_key, category_id FROM manual_overrides")) == {
        "k1": cats[0], "k2": cats[1], "n": cats[2], "k4": cats[3]}
    c.close()


def test_migration_2_to_3(tmp_path):
    from importlib import resources
    schema = resources.files("app.store").joinpath("schema.sql").read_text(encoding="utf-8")
    v2 = _strip_v3_columns(schema).replace("user_version = 4", "user_version = 2")
    path = tmp_path / "t.db"
    raw = sqlite3.connect(path)
    raw.executescript(v2)
    raw.execute("INSERT INTO accounts(id, number, label, kind) VALUES (1, 'A1', 'CC', 'checking')")
    raw.execute("INSERT INTO categories(id, name, kind) VALUES (1, 'Divers', 'expense')")
    raw.execute("INSERT INTO rules(id, pattern, match, category_id, priority) VALUES (1, 'x', 'contains', 1, 1)")
    cols = "(id, account_id, tx_key, op_date, label, label_norm, amount_cents, category_id, rule_id, manual, mirror_of)"
    rows = [(1, 'k1', -100, 1, None, 1, None), (2, 'k2', -100, 1, 1, 0, None),
            (3, 'k3', 100, 1, None, 0, 1), (4, 'k4', 100, None, None, 0, None),
            (5, 'k5', 100, None, None, 0, 4)]
    for i, key, cents, cat, rule, manual, mirror in rows:
        raw.execute(f"INSERT INTO transactions{cols} VALUES (?, 1, ?, '2024-01-01', 'a', 'a', ?, ?, ?, ?, ?)",
                    (i, key, cents, cat, rule, manual, mirror))
    raw.commit()
    raw.close()
    c = connect(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("SELECT id, classified_by, confidence, suggested_category_id, suggestion_reason "
                     "FROM transactions ORDER BY id").fetchall() == [
        (1, "manual", None, None, None), (2, "rule", None, None, None),
        (3, "pair", None, None, None), (4, None, None, None, None), (5, None, None, None, None)]
    c.close()
    c = connect(path)       # deuxième ouverture : rien à migrer
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("SELECT classified_by FROM transactions ORDER BY id").fetchall() == [
        ("manual",), ("rule",), ("pair",), (None,), (None,)]
    c.close()


def test_classified_by_check_constraint(conn):
    conn.execute("INSERT INTO accounts(id, number, label, kind) VALUES (1, 'A1', 'CC', 'checking')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents, "
                     "classified_by) VALUES (1, 'k', '2024-01-01', 'a', 'a', 1, 'bogus')")


def test_insert_transaction_reapplies_override_with_classified_by(conn):
    from app.store.repo import insert_transaction
    conn.execute("INSERT INTO accounts(id, number, label, kind) VALUES (1, 'A1', 'CC', 'checking')")
    conn.execute("INSERT INTO categories(id, name, kind) VALUES (1, 'Divers', 'expense')")
    conn.execute("INSERT INTO manual_overrides(tx_key, category_id) VALUES ('kM', 1)")
    a = insert_transaction(conn, None, 1, "kM", "2024-01-01", "2024-01-01", "a", "a", -100)
    b = insert_transaction(conn, None, 1, "kN", "2024-01-01", "2024-01-01", "b", "b", -100)
    assert conn.execute("SELECT manual, category_id, classified_by FROM transactions WHERE id = ?",
                        (a,)).fetchone() == (1, 1, "manual")
    assert conn.execute("SELECT manual, category_id, classified_by FROM transactions WHERE id = ?",
                        (b,)).fetchone() == (0, None, None)


def test_failed_migration_rolls_back_and_closes(tmp_path, monkeypatch):
    from importlib import resources
    import app.store.db as db
    schema = resources.files("app.store").joinpath("schema.sql").read_text(encoding="utf-8")
    path = tmp_path / "t.db"
    raw = sqlite3.connect(path)
    raw.executescript(_strip_v3_columns(schema).replace("user_version = 4", "user_version = 2"))
    raw.close()
    monkeypatch.setattr(db, "_MIGRATE_2_TO_3", "BEGIN; ALTER TABLE transactions ADD COLUMN classified_by TEXT; "
                                              "ALTER TABLE nope ADD COLUMN x TEXT; COMMIT;")
    with pytest.raises(sqlite3.Error):
        connect(path)
    raw = sqlite3.connect(path)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 2
    assert "classified_by" not in [r[1] for r in raw.execute("PRAGMA table_info(transactions)")]
    raw.close()


def test_migration_3_to_4_adds_suggestion_support(tmp_path):
    from importlib import resources
    schema = resources.files("app.store").joinpath("schema.sql").read_text(encoding="utf-8")
    v3 = _as_v4(schema).replace(",\n    suggestion_support INTEGER NULL\n", "\n").replace("user_version = 4", "user_version = 3")
    assert "suggestion_support" not in v3 and "user_version = 3" in v3
    path = tmp_path / "t.db"
    raw = sqlite3.connect(path)
    raw.executescript(v3)
    raw.execute("INSERT INTO accounts(id, number, label, kind) VALUES (1, 'A1', 'CC', 'checking')")
    raw.execute("INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents, "
                "confidence, suggestion_reason) VALUES (1, 'k', '2024-01-01', 'a', 'a', -1, 0.5, 'r')")
    raw.commit()
    raw.close()
    c = connect(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("SELECT confidence, suggestion_reason, suggestion_support FROM transactions").fetchone() == (
        0.5, "r", None)
    c.close()


def test_migration_4_to_5_adds_seed_dismissed(tmp_path):
    from importlib import resources
    schema = resources.files("app.store").joinpath("schema.sql").read_text(encoding="utf-8")
    path = tmp_path / "t.db"
    raw = sqlite3.connect(path)
    raw.executescript(_as_v4(schema))
    raw.close()
    c = connect(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("SELECT COUNT(*) FROM seed_dismissed").fetchone()[0] == 0
    c.close()


def test_new_database_has_external_sources(tmp_path):
    c = connect(tmp_path / "t.db")
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"bank_links", "bank_auth_states", "external_accounts", "external_transactions", "sync_runs"} <= tables
    assert "source" in [r[1] for r in c.execute("PRAGMA table_info(transactions)")]
    c.close()


def test_migration_from_v5_marks_existing_transactions_pdf(tmp_path):
    from importlib import resources
    path = tmp_path / "t.db"
    raw = sqlite3.connect(path)
    raw.executescript(_as_v5(resources.files("app.store").joinpath("schema.sql").read_text(encoding="utf-8")))
    raw.execute("INSERT INTO accounts(id, number, label, kind) VALUES (1, 'A1', 'CC', 'checking')")
    raw.execute("INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents) "
                "VALUES (1, 'k', '2025-01-05', 'OP', 'op', 100)")
    raw.commit()
    raw.close()
    c = connect(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("SELECT source FROM transactions").fetchall() == [("pdf",)]
    assert c.execute("SELECT COUNT(*) FROM bank_links").fetchone()[0] == 0


# copie figée du schéma v7 (avant les tickets de caisse), pour tester la migration 7 -> 8
_V7_SCHEMA = (Path(__file__).parent / "schema_v7.sql").read_text(encoding="utf-8")


def test_fresh_db_is_v8_with_receipt_tables(tmp_path):
    conn = connect(tmp_path / "x.db")
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    for t in ("receipts", "receipt_slips", "receipt_lines", "receipt_payments", "aisles", "aisle_families",
              "mail_sync"):
        assert conn.execute("SELECT name FROM sqlite_master WHERE name = ?", (t,)).fetchone()
    conn.close()


def test_v7_db_migrates_to_v8(tmp_path):
    path = tmp_path / "t.db"
    raw = sqlite3.connect(path)
    raw.executescript(_V7_SCHEMA)
    assert raw.execute("PRAGMA user_version").fetchone()[0] == 7
    raw.execute("INSERT INTO accounts(id, number, label, kind) VALUES (1, 'A1', 'CC', 'checking')")
    raw.execute("INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents) "
                "VALUES (1, 'k', '2024-01-01', 'a', 'a', -100)")
    raw.commit()
    raw.close()
    c = connect(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("SELECT tx_key, amount_cents, source FROM transactions").fetchall() == [("k", -100, "pdf")]
    for t in ("receipts", "receipt_slips", "receipt_lines", "receipt_payments", "aisles", "aisle_families",
              "mail_sync"):
        assert c.execute("SELECT name FROM sqlite_master WHERE name = ?", (t,)).fetchone()
    assert c.execute("SELECT name FROM sqlite_master WHERE name = 'idx_receipts_tx_key'").fetchone()
    # les tables neuves sont utilisables, contraintes comprises
    c.execute("INSERT INTO receipts(store, sha256, stored_path, origin, status, imported_at) "
              "VALUES ('superu', 'h', 'p.pdf', 'upload', 'ok', '2025-01-01')")
    with pytest.raises(sqlite3.IntegrityError):
        c.execute("INSERT INTO receipts(store, sha256, stored_path, origin, status, imported_at) "
                  "VALUES ('superu', 'h2', 'p.pdf', 'bogus', 'ok', '2025-01-01')")
    c.close()


_WALLET_TABLES = {"wallets", "wallet_snapshots", "wallet_positions", "validator_labels", "hidden_mints"}


def test_fresh_schema_has_wallet_tables(tmp_path):
    c = connect(tmp_path / "t.db")
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert _WALLET_TABLES <= tables
    c.close()


def test_migrate_6_to_7(tmp_path):
    from importlib import resources
    path = tmp_path / "t.db"
    raw = sqlite3.connect(path)
    raw.executescript(_as_v6(resources.files("app.store").joinpath("schema.sql").read_text(encoding="utf-8")))
    raw.execute("INSERT INTO accounts(id, number, label, kind) VALUES (1, 'A1', 'CC', 'checking')")
    raw.commit()
    raw.close()
    c = connect(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert c.execute("SELECT number FROM accounts").fetchall() == [("A1",)]
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert _WALLET_TABLES <= tables
    c.close()


def test_wallet_delete_cascades(conn):
    conn.execute("INSERT INTO wallets(id, address, label, created_at) VALUES (1, 'ADDR_FICTIVE', 'Test', '2026-01-01')")
    conn.execute("INSERT INTO wallet_snapshots(id, wallet_id, taken_at, status) VALUES (1, 1, '2026-01-01', 'ok')")
    conn.execute("INSERT INTO wallet_positions(snapshot_id, kind, amount) VALUES (1, 'sol', '1.5')")
    conn.commit()
    conn.execute("DELETE FROM wallets WHERE id = 1")
    assert conn.execute("SELECT COUNT(*) FROM wallet_snapshots").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM wallet_positions").fetchone()[0] == 0
