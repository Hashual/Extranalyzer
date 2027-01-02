"""Mois de prise en compte : une opération comptée dans un autre mois que celui de sa date, qui ne change jamais
(données fictives)."""
import re
import sqlite3
from datetime import date
from decimal import Decimal
from importlib import resources

import pytest
from fastapi.testclient import TestClient

from app.analytics import budget, flows, subscriptions, yearly
from app.analytics.periods import Period
from app.analytics.recurring import recurring
from app.analytics.totals import ANALYSIS_FROM, by_category, data_range, monthly_series, scope_clause, totals
from app.auth import hash_password
from app.classify.pipeline import on_new_transactions, reclassify
from app.config import Settings
from app.importer.creditmutuel import CreditMutuelParser
from app.importer.service import delete_document, import_pdf, reanalyse_all
from app.main import create_app
from app.store import repo
from app.store.db import SCHEMA_VERSION, connect
from app.tabs import epargne
from app.tabs._params import Scope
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


# --- Analyses ----------------------------------------------------------------------------------------------
# Loyer de 650 € le 5 de chaque mois de juillet à décembre 2026, celui de janvier viré le 30 décembre ; salaire de
# 2 000 € le 3. Nous sommes le 2 janvier 2027 : aucune opération n'est encore datée de janvier.

TODAY = date(2027, 1, 2)
DECEMBER = Period(date(2026, 12, 1), date(2026, 12, 31))
JANUARY = Period(date(2027, 1, 1), date(2027, 1, 31))
YEAR = Period(date(2027, 1, 1), date(2027, 12, 31))
RENT = Decimal("650.00")


@pytest.fixture
def rent(conn):
    """Identifiant du loyer de janvier, payé le 30 décembre."""
    for m in range(7, 13):
        tx(conn, f"2026-{m:02d}-05", -65000)
        tx(conn, f"2026-{m:02d}-03", 200000, "VIR SALAIRE")
    early = tx(conn, "2026-12-30", -65000)
    conn.execute("UPDATE transactions SET manual = 1, classified_by = 'manual', category_id = CASE WHEN amount_cents < 0 "
                 "THEN 6 ELSE 1 END")
    return early


def test_monthly_totals_follow_the_chosen_month(conn, rent):
    assert totals(conn, DECEMBER, None).expenses == 2 * RENT and totals(conn, JANUARY, None).expenses == 0
    repo.set_counted_month(conn, rent, "2027-01")
    assert totals(conn, DECEMBER, None).expenses == totals(conn, JANUARY, None).expenses == RENT
    assert by_category(conn, JANUARY, None, "expense", "parent") == [(6, "Logement", RENT)]
    both = monthly_series(conn, Period(DECEMBER.start, JANUARY.end), None)
    assert [(m["month"], m["expenses"]) for m in both] == [("2026-12", RENT), ("2027-01", RENT)]


def test_the_rent_is_recurring_up_to_the_chosen_month(conn, rent):
    repo.set_counted_month(conn, rent, "2027-01")
    [found] = recurring(conn, Period(date(2026, 7, 1), JANUARY.end), None)
    assert found["last_month"] == "2027-01" and found["current_amount"] == RENT


def _target(conn):
    conn.execute("INSERT INTO budget_targets VALUES (6, '2026-01', 70000, 'x')")


def _housing(conn, p, today=TODAY):
    return next(r for r in budget.summary(conn, p, None, today)["rows"] if r["id"] == 6)


def test_a_rent_paid_in_advance_is_neither_early_nor_counted_twice(conn, rent):
    """Le loyer part d'habitude le 5 : compté le 1er, il ne met pas le budget « à surveiller » et n'est plus attendu."""
    _target(conn)
    repo.set_counted_month(conn, rent, "2027-01")
    january = _housing(conn, JANUARY)
    assert (january["spent"], january["projection"], january["status"]) == (65000, 65000, "ok")
    december = _housing(conn, DECEMBER)
    assert (december["spent"], december["status"]) == (65000, "ok")


def test_the_projection_still_expects_the_other_costs_of_the_month(conn, rent):
    for m in range(7, 13):
        t = tx(conn, f"2026-{m:02d}-10", -2000, "PRLV ASSURANCE")
        conn.execute("UPDATE transactions SET category_id = 6, manual = 1, classified_by = 'manual' WHERE id = ?", (t,))
    repo.set_counted_month(conn, rent, "2027-01")
    assert _housing(conn, JANUARY)["projection"] == 67000
    tx(conn, "2027-01-07", 200000, "VIR SALAIRE")
    assert _housing(conn, JANUARY, date(2027, 1, 7))["projection"] == 67000        # le 5 est passé
    assert _housing(conn, JANUARY, date(2027, 1, 11))["projection"] == 65000


def test_a_month_to_come_already_paid_is_not_expected_again(conn, rent):
    """Compté en février alors que nous sommes en janvier : la projection de l'année attend encore onze loyers."""
    repo.set_counted_month(conn, rent, "2027-02")
    assert _housing(conn, YEAR)["projection"] == 12 * 65000


def test_analyses_show_a_month_whose_only_operation_was_paid_before(conn, rent):
    repo.set_counted_month(conn, rent, "2027-01")
    january = flows.summary(conn, JANUARY, None, TODAY)
    assert [(i["name"], i["amount"]) for i in january["flow"]["targets"]] == [("Logement", 65000)]
    assert [r["amount"] for r in january["breakdown"]] == [65000]
    december = flows.summary(conn, DECEMBER, None, TODAY)
    assert [r["amount"] for r in december["breakdown"]] == [65000]
    assert sum(a or 0 for a in december["calendar"]["amounts"]) == 65000
    assert december["rhythm"]["spent"] == 65000


def test_the_pace_of_the_month_counts_the_rent_once(conn, rent):
    repo.set_counted_month(conn, rent, "2027-01")
    tx(conn, "2027-01-02", 100, "VIR DIVERS")
    january = flows.summary(conn, JANUARY, None, TODAY)
    assert january["calendar"]["amounts"][0] == 65000
    assert (january["rhythm"]["spent"], january["rhythm"]["projection"]) == (65000, 65000)


def test_yearly_review_moves_the_rent_but_tells_its_real_day(conn, rent):
    assert yearly.review(conn, 2026, None, TODAY)["totals"]["expenses"] == 7 * 65000
    repo.set_counted_month(conn, rent, "2027-01")
    assert yearly.review(conn, 2026, None, TODAY)["totals"]["expenses"] == 6 * 65000
    tx(conn, "2027-01-02", 100, "VIR DIVERS")
    conn.execute("UPDATE transactions SET label_norm = 'AGENCE', label = 'AGENCE' WHERE id = ?", (rent,))
    year = yearly.review(conn, 2027, None, TODAY)
    assert year["totals"]["expenses"] == 65000
    assert year["facts"]["largest"]["date"] == "2026-12-30"


def test_subscriptions_statements_and_taxes_keep_the_real_date(conn, rent):
    before = subscriptions.summary(conn, None, TODAY), data_range(conn)
    repo.set_counted_month(conn, rent, "2027-01")
    assert (subscriptions.summary(conn, None, TODAY), data_range(conn)) == before
    where, params = scope_clause(DECEMBER, None, real_dates=True)
    assert conn.execute(f"SELECT COUNT(*) {ANALYSIS_FROM} WHERE {where}", params).fetchone()[0] == 3


def test_data_range_reaches_an_operation_counted_before_all_the_others(conn, rent):
    first = conn.execute("SELECT MIN(id) FROM transactions").fetchone()[0]
    repo.set_counted_month(conn, first, "2026-06")
    assert data_range(conn) == Period(date(2026, 6, 30), date(2026, 12, 30))


def test_savings_flows_follow_the_chosen_month_but_not_the_holdings(conn, rent):
    saved = tx(conn, "2026-12-30", -10000, "VIR LIVRET")
    conn.execute("UPDATE transactions SET category_id = 4, manual = 1, classified_by = 'manual' WHERE id = ?", (saved,))
    repo.set_counted_month(conn, saved, "2027-01")
    flow = epargne.summary(conn, Scope(JANUARY, None, None))
    assert [(m["month"], m["net"]) for m in flow["monthly"]] == [("2027-01", "100.00")]
    assert epargne.summary(conn, Scope(DECEMBER, None, None))["total"]["net"] == "0.00"


# --- Commande, listes et export ------------------------------------------------------------------------------

PASSWORD, H = "mot-de-passe-test", {"X-Extranalyzer": "1"}
DEC_Q = {"start": "2026-12-01", "end": "2026-12-31"}
JAN_Q = {"start": "2027-01-01", "end": "2027-01-31"}


@pytest.fixture
def web(tmp_path):
    """Deux loyers de 650 € en décembre (ids renvoyés), un achat à classer le 31."""
    settings = Settings(data_dir=tmp_path / "data", password_hash=hash_password(PASSWORD), max_upload_mb=1)
    client = TestClient(create_app(settings))
    assert client.post("/api/login", json={"password": PASSWORD}, headers=H).status_code == 200
    c = connect(settings.data_dir / "extranalyzer.db")
    housing = c.execute("SELECT id FROM categories WHERE name = 'Logement'").fetchone()[0]
    c.execute("INSERT INTO accounts(id, number, label, kind) VALUES (1, 'A1', 'Courant fictif', 'checking')")
    rents = [tx(c, "2026-12-05", -65000), tx(c, "2026-12-30", -65000)]
    c.execute("UPDATE transactions SET manual = 1, classified_by = 'manual', category_id = ?", (housing,))
    unknown = tx(c, "2026-12-31", -2500, "CB INCONNU ZETA")
    c.commit()
    yield client, housing, rents, unknown
    c.close()


def _get(client, path, **params):
    r = client.get(f"/api/tabs{path}", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def _month(client, tx_id, month, tab="transactions"):
    path = f"/api/tabs/{'transactions' if tab == 'transactions' else 'categories/transactions'}/{tx_id}/month"
    return client.post(path, json={"month": month}, headers=H)


@pytest.mark.parametrize("tab", ["transactions", "categories"])
def test_the_operation_is_listed_in_both_months_and_counted_once(web, tab):
    client, housing, (first, second), unknown = web
    moved = _month(client, second, "2027-01", tab)
    assert moved.status_code == 200
    assert {k: moved.json()[k] for k in ("op_date", "counted_month")} == {"op_date": "2026-12-30", "counted_month": "2027-01"}

    december = _get(client, "/transactions/list", **DEC_Q)
    assert [(t["id"], t["counted_month"], t["elsewhere"]) for t in december["items"]] == [
        (unknown, None, False), (second, "2027-01", True), (first, None, False)]
    assert (december["total"], december["elsewhere"], december["debits"]) == (3, 1, "-675.00")
    january = _get(client, "/transactions/list", **JAN_Q)
    assert [(t["id"], t["op_date"], t["elsewhere"]) for t in january["items"]] == [(second, "2026-12-30", False)]
    assert (january["elsewhere"], january["debits"]) == (0, "-650.00")
    both = _get(client, "/transactions/list", start="2026-12-01", end="2027-01-31")
    assert (both["total"], both["elsewhere"], both["debits"]) == (3, 0, "-1325.00")

    for query, ids in ((DEC_Q, [second, first]), (JAN_Q, [second])):
        detail = _get(client, f"/categories/{housing}", **query)
        assert detail["amount"] == "650.00"
        assert [t["id"] for t in detail["transactions"]] == ids and detail["transactions_total"] == len(ids)
        assert _get(client, "/overview/summary", **query)["by_category"][0]["amount"] == "650.00"

    assert _month(client, second, None, tab).json()["counted_month"] is None
    assert _get(client, "/transactions/list", **DEC_Q)["debits"] == "-1325.00"
    assert _get(client, "/transactions/list", **JAN_Q)["total"] == 0


def test_refused_months_change_nothing(web):
    client, _, (_, second), _ = web
    assert _month(client, 999, "2027-01").status_code == 404
    for month in ("2028-02", "2026-13", "demain", ""):
        r = _month(client, second, month)
        assert r.status_code == 422 and isinstance(r.json()["detail"], str)
    assert client.post(f"/api/tabs/transactions/{second}/month", json={}, headers=H).status_code == 422
    assert _get(client, "/transactions/list", **DEC_Q)["elsewhere"] == 0


def test_the_export_says_where_each_operation_counts(web):
    client, _, (_, second), _ = web
    _month(client, second, "2027-01")
    r = client.get("/api/tabs/transactions/export.csv", params={**DEC_Q, "sort": "date_asc"})
    rows = [line.split(";") for line in r.text.lstrip("\ufeff").splitlines()]
    assert rows[0][-1] == "Compté en"
    assert [(row[0], row[-1]) for row in rows[1:]] == [
        ("2026-12-05", "2026-12"), ("2026-12-30", "2027-01"), ("2026-12-31", "2026-12")]


def test_operations_to_classify_stay_at_their_date(web):
    """La pastille ouvre « À classer » sur toutes les dates connues : une opération reportée au-delà y reste visible."""
    client, _, _, unknown = web
    assert _month(client, unknown, "2027-01").status_code == 200
    assert [g["count"] for g in _get(client, "/a_classer/list", **DEC_Q)["groups"]] == [1]
    assert client.get("/api/meta").json()["data_range"] == {"min": "2026-12-05", "max": "2026-12-31"}
