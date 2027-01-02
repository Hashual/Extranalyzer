"""Mois de prise en compte : une opération comptée dans un autre mois que celui de sa date, qui ne change jamais
(données fictives)."""
import re
from datetime import date
from importlib import resources
from pathlib import Path
import sqlite3

import pytest

from app.classify.pipeline import on_new_transactions, reclassify
from app.importer.creditmutuel import CreditMutuelParser
from app.importer.service import delete_document, import_pdf, reanalyse_all
from app.store import repo
from app.store.db import SCHEMA_VERSION, connect
from pdfgen import FSection, FTx, make_statement

CC = "C/C EUROCOMPTE TEST N° 00000000001 en euros (GD)"


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    c.executescript("""
        INSERT INTO accounts(id,number,label,kind) VALUES (1,'A1','Courant','checking'),(2,'A2','Livret','savings');
        INSERT INTO categories(id,name,parent_id,kind) VALUES (1,'Salaire',NULL,'income'),(4,'Épargne',NULL,'savings'),
                                                              (6,'Logement',NULL,'expense');
        """)
    yield c
    c.close()


def tx(conn, day, cents, label="PRLV LOYER", acc=1, mirror=None):
    n = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
    return conn.execute("INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents, mirror_of) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)", (acc, f"k{n}", day, label, label, cents, mirror)).lastrowid


def dates(conn, tx_id):
    return conn.execute("SELECT op_date, moved_to, budget_date FROM transactions WHERE id = ?", (tx_id,)).fetchone()


# --- Base ------------------------------------------------------------------------------------------------

def test_migrate_16_to_17_keeps_operations(tmp_path):
    schema = resources.files("app.store").joinpath("schema.sql").read_text(encoding="utf-8")
    v16 = re.sub(r"-- v17 :.*?-- fin v17\n\n?", "", schema, flags=re.S).replace("user_version = 17", "user_version = 16")
    assert "month_overrides" not in v16 and "budget_date" not in v16 and "user_version = 16" in v16
    raw = sqlite3.connect(tmp_path / "v16.db")
    raw.executescript(v16)
    raw.execute("INSERT INTO accounts(id, number, label, kind) VALUES (1, 'A1', 'Courant', 'checking')")
    tx(raw, "2026-12-30", -65000)
    raw.commit()
    raw.close()
    c, fresh = connect(tmp_path / "v16.db"), connect(tmp_path / "neuf.db")
    assert c.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert dates(c, 1) == ("2026-12-30", None, "2026-12-30")
    columns = "SELECT name, type, hidden FROM pragma_table_xinfo('transactions')"
    assert c.execute(columns).fetchall() == fresh.execute(columns).fetchall()
    indexes = "SELECT name, sql FROM sqlite_master WHERE tbl_name IN ('transactions', 'month_overrides') ORDER BY name"
    assert [r[0] for r in c.execute(indexes)] == [r[0] for r in fresh.execute(indexes)]
    c.close()
    fresh.close()


# --- Choix du mois ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("day, month, counted", [
    ("2026-12-30", "2027-01", "2027-01-01"),            # reporté : le 1er
    ("2026-12-02", "2026-11", "2026-11-30"),            # avancé : le dernier jour
    ("2024-03-01", "2024-02", "2024-02-29"),
    ("2026-12-30", "2027-12", "2027-12-01"),
    ("2026-12-30", "2025-12", "2025-12-31"),
])
def test_an_operation_counts_on_the_nearest_day_of_the_chosen_month(conn, day, month, counted):
    t = tx(conn, day, -65000)
    repo.set_counted_month(conn, t, month)
    assert dates(conn, t) == (day, counted, counted)


def test_only_the_chosen_rent_moves_and_it_can_come_back(conn):
    first, second = tx(conn, "2026-12-30", -65000), tx(conn, "2026-12-30", -65000)
    repo.set_counted_month(conn, second, "2027-01")
    assert dates(conn, first)[2] == "2026-12-30" and dates(conn, second)[2] == "2027-01-01"
    for back in (None, "2026-12"):
        repo.set_counted_month(conn, second, "2027-01")
        repo.set_counted_month(conn, second, back)
        assert dates(conn, second) == ("2026-12-30", None, "2026-12-30")
        assert conn.execute("SELECT COUNT(*) FROM month_overrides").fetchone()[0] == 0


@pytest.mark.parametrize("month", ["2028-01", "2025-11", "2026-13", "2026-1", "janvier", "", "２０２７-01"])
def test_impossible_months_are_refused(conn, month):
    t = tx(conn, "2026-12-30", -65000)
    with pytest.raises(ValueError):
        repo.set_counted_month(conn, t, month)
    assert dates(conn, t)[1] is None


# --- Virements internes ------------------------------------------------------------------------------------

def test_a_mirror_leg_follows_its_source(conn):
    out, into = tx(conn, "2026-12-30", -10000, "VIR LIVRET"), tx(conn, "2026-12-31", 10000, "VIR LIVRET", acc=2)
    repo.set_counted_month(conn, out, "2027-01")
    assert dates(conn, into)[1] is None                         # pas encore appariée
    reclassify(conn)
    assert conn.execute("SELECT mirror_of FROM transactions WHERE id = ?", (into,)).fetchone()[0] == out
    assert dates(conn, into)[1] == "2027-01-01"
    with pytest.raises(ValueError, match="virement"):
        repo.set_counted_month(conn, into, "2026-11")
    repo.set_counted_month(conn, out, None)
    assert dates(conn, into)[1] is None


def test_an_unpaired_leg_takes_back_its_own_month(conn):
    out, into = tx(conn, "2026-12-30", -10000, "VIR LIVRET"), tx(conn, "2026-12-31", 10000, "VIR LIVRET", acc=2)
    reclassify(conn)
    repo.set_counted_month(conn, out, "2027-01")
    conn.execute("UPDATE accounts SET kind = 'checking' WHERE id = 2")      # plus un livret : la paire se défait
    reclassify(conn)
    assert dates(conn, into)[1] is None and dates(conn, out)[1] == "2027-01-01"


# --- Relevés réimportés ou relus ---------------------------------------------------------------------------

def _statement(tmp_path):
    section = FSection(CC, ("CREDITEUR", "11/03/2024", "100,00"), ("CREDITEUR", "10/04/2024", "87,50"), [
        FTx("11/03/2024", "11/03/2024", ["PAIEMENT CB 0703 VILLEA", "MAGASIN ALPHA CARTE 0000"], debit="2,50"),
        FTx("30/03/2024", "30/03/2024", ["PRLV SEPA BETA"], debit="10,00")])
    return make_statement(tmp_path / "a.pdf", "10 avril 2024", [section]).read_bytes()


@pytest.fixture
def imported(tmp_path):
    c = connect(tmp_path / "releve.db")
    data, pdf_dir, parsers = _statement(tmp_path), tmp_path / "pdfs", [CreditMutuelParser()]
    import_pdf(c, data, "a.pdf", pdf_dir, parsers, on_new_transactions)
    t = c.execute("SELECT id FROM transactions WHERE amount_cents = -1000").fetchone()[0]
    repo.set_counted_month(c, t, "2024-04")
    c.commit()
    yield c, data, pdf_dir, parsers
    c.close()


def _beta(c):
    return c.execute("SELECT op_date, budget_date FROM transactions WHERE amount_cents = -1000").fetchall()


def test_the_month_survives_a_deleted_then_reimported_statement(imported):
    c, data, pdf_dir, parsers = imported
    delete_document(c, 1, pdf_dir, on_new_transactions)
    assert _beta(c) == []
    import_pdf(c, data, "a.pdf", pdf_dir, parsers, lambda conn, ids: None)
    assert _beta(c) == [("2024-03-30", "2024-04-01")]


def test_the_month_survives_a_label_read_differently(imported):
    c, _, pdf_dir, parsers = imported

    class Reworded(CreditMutuelParser):
        def parse(self, *args, **kwargs):
            document = super().parse(*args, **kwargs)
            for section in document.sections:
                for i, t in enumerate(section.transactions):
                    section.transactions[i] = type(t)(t.op_date, t.value_date, f"{t.label} RELU", t.amount)
            return document

    before = c.execute("SELECT tx_key FROM month_overrides").fetchall()
    [report] = reanalyse_all(c, pdf_dir, [Reworded()], on_new_transactions)
    assert c.execute("SELECT COUNT(*) FROM transactions WHERE label LIKE '%RELU'").fetchone()[0] == 2
    assert c.execute("SELECT tx_key FROM month_overrides").fetchall() != before
    assert _beta(c) == [("2024-03-30", "2024-04-01")]
    assert all(s.orphaned_overrides == 0 for s in report.sections)
