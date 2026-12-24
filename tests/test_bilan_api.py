"""Onglet Bilan annuel : rétrospective d'une année, comparée sur les mêmes dates (données fictives)."""
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.analytics import yearly
from app.analytics.periods import Period
from app.analytics.totals import by_category, monthly_series, totals
from app.auth import hash_password
from app.config import Settings
from app.main import create_app
from app.receipts.aisles import aisle_id
from app.store.db import connect
from app.tabs import bilan as bilan_tab

PASSWORD = "mot-de-passe-test"
H = {"X-Extranalyzer": "1"}
TODAY = date(2026, 5, 20)


class Env:
    def __init__(self, client, conn):
        self.client, self.conn, self.n = client, conn, 0
        self.cat = {name: cid for cid, name in conn.execute("SELECT id, name FROM categories")}

    def tx(self, day, cents, category, label, account=1, by="manual", mirror_of=None):
        self.n += 1
        return self.conn.execute(
            "INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents, category_id,"
            " manual, classified_by, mirror_of) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (account, f"k{self.n}", day, label, label, cents, self.cat[category] if category else None,
             by if category else None, mirror_of)).lastrowid

    def get(self, **params):
        self.conn.commit()
        r = self.client.get("/api/tabs/bilan/summary", params=params)
        assert r.status_code == 200, r.text
        return r.json()

    def drop(self, where, *params):
        self.conn.execute(f"DELETE FROM transactions WHERE mirror_of IS NOT NULL AND {where}", params)
        self.conn.execute(f"DELETE FROM transactions WHERE {where}", params)


@pytest.fixture
def empty(tmp_path, monkeypatch):
    monkeypatch.setattr(bilan_tab, "_today", lambda: TODAY)
    settings = Settings(data_dir=tmp_path / "data", password_hash=hash_password(PASSWORD), max_upload_mb=1)
    client = TestClient(create_app(settings, ["bilan"], start_mail_thread=False))
    assert client.post("/api/login", json={"password": PASSWORD}, headers=H).status_code == 200
    conn = connect(settings.data_dir / "extranalyzer.db")
    conn.execute("INSERT INTO accounts(id, number, label, kind) VALUES (1, 'A1', 'Courant fictif', 'checking'),"
                 " (2, 'A2', 'Livret fictif', 'savings')")
    yield Env(client, conn)
    conn.close()


@pytest.fixture
def env(empty):
    """Aujourd'hui : 20/05/2026. De janvier 2025 à mai 2026, chaque mois : loyer 600 € le 1er (classé par une
    règle), salaire 2 000 € le 3, 100 € vers le livret le 4, marché le 10 et le 20 (100 € en 2025, 120 € en 2026).
    En plus : restaurant (40 € le 15/03/2025, 50 € le 14/02/2026), techno (500 € le 25/05/2025, 900 € le 07/03/2026)."""
    for i in range(17):
        month = f"{2025 + i // 12}-{i % 12 + 1:02d}"
        market = -10000 if i < 12 else -12000
        empty.tx(f"{month}-01", -60000, "Logement", "PRLV SEPA LOYER FICTIF", by="rule")
        empty.tx(f"{month}-03", 200000, "Salaire", "VIR SALAIRE FICTIF")
        source = empty.tx(f"{month}-04", -10000, "Épargne", "VIR VERS LIVRET FICTIF")
        empty.tx(f"{month}-04", 10000, "Épargne", "VIR DE COURANT FICTIF", account=2, by="pair", mirror_of=source)
        empty.tx(f"{month}-10", market, "Courses", "PAIEMENT CB MARCHE FICTIF")
        empty.tx(f"{month}-20", market, "Courses", "PAIEMENT CB MARCHE FICTIF")
    empty.tx("2025-03-15", -4000, "Restauration", "PAIEMENT CB RESTO FICTIF")
    empty.tx("2025-05-25", -50000, "Shopping", "PAIEMENT CB TECHNO FICTIF")
    empty.tx("2026-02-14", -5000, "Restauration", "PAIEMENT CB RESTO FICTIF")
    empty.tx("2026-03-07", -90000, "Shopping", "PAIEMENT CB TECHNO FICTIF")
    return empty


# --- Onglet, choix de l'année ----------------------------------------------------------------------

def test_tab_declaration(empty):
    assert (bilan_tab.TAB.id, bilan_tab.TAB.title, bilan_tab.TAB.order, bilan_tab.TAB.group) == \
        ("bilan", "Bilan annuel", 18, "suivi")
    assert [t["id"] for t in empty.client.get("/api/tabs").json()] == ["bilan"]
    module = empty.client.get("/static/tabs/bilan.js").text
    assert 'export const id = "bilan"' in module and "innerHTML" not in module


def test_no_data_at_all(empty):
    s = empty.get()
    assert s["empty"] and s["years"] == [] and s["year"] == 2026
    assert s["totals"] is None and s["podium"] == [] and s["months"] == [] and s["comparison"] is None
    assert all(v is None for v in s["facts"].values())


def test_default_year_is_current_then_last_with_data(env):
    assert env.get()["year"] == 2026
    env.drop("op_date >= '2026-01-01'")
    s = env.get()
    assert (s["year"], s["years"], s["empty"]) == (2025, [2025], False)


def test_year_without_data_and_bounds(env):
    s = env.get(year=2019)
    assert s["empty"] and s["year"] == 2019 and s["years"] == [2025, 2026]
    assert env.get(year=1900)["empty"] and env.get(year=2200)["empty"]
    for bad in ("1899", "2201", "0", "-5", "abc", "99999999999999999999"):
        assert env.client.get("/api/tabs/bilan/summary", params={"year": bad}).status_code == 422, bad
    assert env.client.get("/api/tabs/bilan/summary", params={"accounts": "x"}).status_code == 422


def test_future_and_absurd_dates_are_ignored(env):
    before = env.get()
    env.tx("2026-06-30", -99900, "Shopping", "PAIEMENT CB FUTUR FICTIF")
    env.tx("2031-01-01", -99900, "Shopping", "PAIEMENT CB FUTUR FICTIF")
    env.tx("0001-01-01", -99900, "Shopping", "PAIEMENT CB ANTIQUE FICTIF")
    assert env.get() == before


# --- Chiffres et comparaison -----------------------------------------------------------------------

def test_totals_compare_the_same_dates(env):
    s = env.get()
    assert (s["start"], s["end"], s["days"], s["in_progress"]) == ("2026-01-01", "2026-05-20", 140, True)
    t = s["totals"]
    assert (t["expenses"], t["income"], t["savings"], t["rate"]) == ("5150.00", "10000.00", "500.00", 0.05)
    assert s["per_day"] == "36.79"
    c = s["comparison"]
    assert (c["available"], c["year"], c["start"], c["end"]) == (True, 2025, "2025-01-01", "2025-05-20")
    assert (c["totals"]["expenses"], c["totals"]["income"]) == ("4040.00", "10000.00")     # sans l'achat du 25 mai


def test_finished_year_is_whole(env):
    s = env.get(year=2025)
    assert (s["start"], s["end"], s["days"], s["in_progress"]) == ("2025-01-01", "2025-12-31", 365, False)
    assert s["partial_start"] is False and s["partial_end"] is False
    assert s["totals"]["expenses"] == "10140.00"
    assert s["comparison"]["available"] is False and s["comparison"]["reason"] == "no_data"
    assert s["comparison"]["totals"] is None


def test_no_comparison_with_an_incomplete_previous_year(env):
    env.drop("op_date < '2025-02-01'")
    c = env.get()["comparison"]
    assert (c["available"], c["reason"], c["since"]) == (False, "starts", "2025-02-01")
    first = env.get(year=2025)
    assert first["partial_start"] and first["start"] == "2025-02-01" and first["days"] == 365 - 31
    assert first["months"][0] == {"month": "2025-01", "expenses": None, "income": None}
    # une première semaine sans opération n'est pas un trou
    env.tx("2025-01-06", -100, "Courses", "PAIEMENT CB MARCHE FICTIF")
    assert env.get()["comparison"]["available"] is True
    assert env.get(year=2025)["start"] == "2025-01-01"


def test_missing_statement_prevents_comparison(env):
    env.drop("op_date LIKE '2025-03-%'")
    c = env.get()["comparison"]
    assert (c["available"], c["reason"], c["months"]) == (False, "gap", ["2025-03"])


def test_missing_statement_in_the_year_itself(env):
    env.drop("op_date LIKE '2026-02-%'")
    s = env.get()
    assert s["gaps"] == ["2026-02"] and s["days"] == 140 - 28
    assert (s["comparison"]["reason"], s["comparison"]["months"]) == ("gap", ["2026-02"])
    assert s["months"][1] == {"month": "2026-02", "expenses": None, "income": None}
    assert s["facts"]["quiet_month"]["month"] == "2026-01"          # février n'est pas « sage », il manque
    streak = s["facts"]["no_spend"]["streak"]
    assert (streak["length"], streak["start"], streak["end"]) == (20, "2026-03-21", "2026-04-09")


def test_past_year_stopped_by_the_data(env, monkeypatch):
    monkeypatch.setattr(bilan_tab, "_today", lambda: date(2027, 2, 1))
    s = env.get()
    assert (s["year"], s["end"], s["in_progress"], s["partial_end"]) == (2026, "2026-05-20", False, True)
    assert s["comparison"]["available"] and s["comparison"]["end"] == "2025-05-20"


def test_leap_day_and_year_edges(empty, monkeypatch):
    assert yearly.year_before(date(2024, 2, 29)) == date(2023, 2, 28)
    assert yearly.year_before(date(2024, 12, 31)) == date(2023, 12, 31)
    monkeypatch.setattr(bilan_tab, "_today", lambda: date(2024, 2, 29))
    for day in ("2023-01-01", "2023-02-28", "2024-01-01", "2024-02-29"):
        empty.tx(day, -1000, "Courses", "PAIEMENT CB MARCHE FICTIF")
    s = empty.get()
    assert (s["end"], s["comparison"]["end"], s["comparison"]["totals"]["expenses"]) == \
        ("2024-02-29", "2023-02-28", "20.00")


# --- Podium, colonnes mensuelles -------------------------------------------------------------------

def test_podium_and_evolution(env):
    env.tx("2026-04-02", -500000, None, "PAIEMENT CB INCONNU FICTIF")      # « À classer » : pas une catégorie
    s = env.get()
    assert [(p["name"], p["amount"], p["previous"]) for p in s["podium"]] == [
        ("Logement", "3000.00", "3000.00"), ("Courses", "1200.00", "1000.00"), ("Shopping", "900.00", "0.00")]
    assert s["podium"][0]["share"] == pytest.approx(3000 / 10150)
    assert s["totals"]["unclassified_debits"] == "5000.00"
    env.drop("op_date < '2026-01-01'")
    assert [p["previous"] for p in env.get()["podium"]] == [None, None, None]


def test_podium_shares_ignore_refunded_categories(env):
    """Une catégorie remboursée au-delà de ses dépenses réduit le total : les parts ne dépassent pas 100 % pour autant."""
    env.tx("2026-04-12", 400000, "Shopping", "PAIEMENT CB TECHNO FICTIF")
    s = env.get()
    assert s["totals"]["expenses"] == "1150.00"
    assert [p["name"] for p in s["podium"]] == ["Logement", "Courses", "Restauration"]
    assert sum(p["share"] for p in s["podium"]) == pytest.approx(1)


def test_months_add_up_to_the_totals(env):
    env.tx("2026-04-12", 2000, "Courses", "PAIEMENT CB MARCHE FICTIF")     # remboursement
    env.tx("2026-04-13", -1500, None, "PAIEMENT CB INCONNU FICTIF")
    env.tx("2026-04-14", 7700, None, "VIR INCONNU FICTIF")                 # crédit à classer : pas un revenu
    for year in (2025, 2026):
        s = env.get(year=year)
        assert [m["month"] for m in s["months"]] == [f"{year}-{m:02d}" for m in range(1, 13)]
        for key in ("expenses", "income"):
            assert sum(float(m[key] or 0) for m in s["months"]) == pytest.approx(float(s["totals"][key]))
    assert s["months"][5] == {"month": "2026-06", "expenses": None, "income": None}      # à venir
    assert s["totals"]["unclassified_credits"] == "77.00"


def test_same_figures_as_the_other_tabs(env):
    """Le bilan lit les opérations une seule fois : ses totaux restent ceux de totals() et by_category()."""
    env.tx("2026-04-12", 2000, "Courses", "PAIEMENT CB MARCHE FICTIF")
    env.tx("2026-04-13", -1500, None, "PAIEMENT CB INCONNU FICTIF")
    env.tx("2026-04-14", 7700, None, "VIR INCONNU FICTIF")
    env.tx("2026-04-15", -30000, "Salaire", "TROP PERCU FICTIF")
    source = env.tx("2026-04-16", -4000, None, "VIR INTERNE FICTIF")
    env.tx("2026-04-16", 4000, None, "VIR INTERNE FICTIF", account=2, mirror_of=source)
    env.tx("2026-04-17", -2500, "Épargne", "RETRAIT LIVRET FICTIF", account=2)
    env.conn.commit()
    for accounts in (None, [1], [2], [1, 2]):
        s = yearly.review(env.conn, 2026, accounts, TODAY)
        for figures, p in ((s["totals"], Period(s["start"], s["end"])),
                           (s["comparison"]["totals"], Period(s["comparison"]["start"], s["comparison"]["end"]))):
            if figures is None:
                continue
            t = totals(env.conn, p, accounts)
            assert [figures[k] for k in ("expenses", "income", "savings", "unclassified_debits",
                                         "unclassified_credits")] == \
                [int(x * 100) for x in (t.expenses, t.income, t.savings_net, t.unclassified_debits,
                                        t.unclassified_credits)]
        p = Period(s["start"], s["end"])
        expected = [(cid, name, int(x * 100)) for cid, name, x in by_category(env.conn, p, accounts, "expense", "parent")
                    if cid is not None and x > 0]
        assert [(c["id"], c["name"], c["amount"]) for c in s["podium"]] == expected[:3]
        series = {m["month"]: (int(m["expenses"] * 100), int(m["income"] * 100))
                  for m in monthly_series(env.conn, p, accounts)}
        assert {m["month"]: (m["expenses"], m["income"]) for m in s["months"] if m["expenses"] is not None} == series


# --- Faits marquants -------------------------------------------------------------------------------

def test_merchants_ignore_recurring_charges_not_regular_shops(env):
    f = env.get()["facts"]
    # Le marché coûte le même prix chaque mois, mais on y passe deux fois par mois : ce n'est pas un abonnement.
    assert f["favorite"] == {"name": "MARCHE FICTIF", "search": "MARCHE FICTIF", "count": 10, "amount": "1200.00"}
    assert f["costliest"]["name"] == "MARCHE FICTIF"
    assert f["recurring"] == {"count": 1, "active": 1, "paid": "3000.00", "per_month": "600.00", "yearly": "7200.00"}
    env.tx("2026-04-02", -400000, "Logement", "VIR SEPA CAUTION FICTIVE")  # un virement n'est pas un commerçant
    env.tx("2026-04-02", -500000, "Impôts & taxes", "PRLV SEPA IMPOT FICTIF")
    f = env.get()["facts"]
    assert f["costliest"]["name"] == "MARCHE FICTIF" and f["largest"]["name"] == "IMPOT FICTIF"


def test_recurring_cost_follows_a_price_increase(env):
    """La période stable de recurring() s'arrête à la hausse : la charge est toujours payée, à son nouveau prix."""
    for i in range(12):
        env.tx(f"{2025 + (i + 5) // 12}-{(i + 5) % 12 + 1:02d}-08", -1000 if i < 9 else -1500, "Loisirs",
               "PRLV SEPA STREAM FICTIF")
    r = env.get()["facts"]["recurring"]
    assert r == {"count": 2, "active": 2, "paid": "3065.00", "per_month": "615.00", "yearly": "7380.00"}


def test_two_contracts_with_the_same_creditor(env):
    """Deux prélèvements par mois sous le même libellé sont deux contrats ; deux retraits restent des retraits."""
    for i in range(17):
        month = f"{2025 + i // 12}-{i % 12 + 1:02d}"
        for day, cents in ((5, -4500), (12, -4000)):
            env.tx(f"{month}-{day:02d}", cents, "Impôts & taxes", "PRLV SEPA ASSUREUR FICTIF")
            env.tx(f"{month}-{day:02d}", -5000, "Loisirs", "RETRAIT DAB FICTIF")
    f = env.get()["facts"]
    assert (f["recurring"]["count"], f["recurring"]["per_month"]) == (2, "685.00")
    env.drop("label LIKE '%TECHNO%'")
    assert env.get()["facts"]["largest"]["name"] != "ASSUREUR FICTIF"


def test_recurring_charge_stopped_during_the_year(env):
    for month in ("2025-11", "2025-12", "2026-01", "2026-02"):
        env.tx(f"{month}-08", -1000, "Loisirs", "PRLV SEPA STREAM FICTIF")
    r = env.get()["facts"]["recurring"]
    assert r == {"count": 2, "active": 1, "paid": "3020.00", "per_month": "600.00", "yearly": "7200.00"}


def test_recurring_charges_not_debited_yet_in_january(env, monkeypatch):
    monkeypatch.setattr(bilan_tab, "_today", lambda: date(2026, 1, 5))
    for month in range(1, 13):
        env.tx(f"2025-{month:02d}-18", -5000, "Loisirs", "PRLV SEPA STREAM FICTIF")
    r = env.get()["facts"]["recurring"]
    assert r == {"count": 2, "active": 2, "paid": "600.00", "per_month": "650.00", "yearly": "7800.00"}


def test_same_merchant_under_two_payment_modes(env):
    env.tx("2026-04-11", -100000, "Courses", "PAIEMENT MOB MARCHE FICTIF")
    f = env.get()["facts"]
    assert (f["favorite"]["count"], f["favorite"]["amount"]) == (11, "2200.00")
    assert f["costliest"]["amount"] == "2200.00"


def test_search_text_is_found_in_the_raw_label(env):
    env.conn.execute("UPDATE transactions SET label = 'PAIEMENT CB 1005 MARCHE REF12345678 FICTIF CARTE 0000' "
                     "WHERE label_norm = 'PAIEMENT CB MARCHE FICTIF'")
    env.conn.execute("UPDATE transactions SET label = 'PAIEMENT CB 0703 TECHNO FICTIF CARTE 0000' "
                     "WHERE label_norm = 'PAIEMENT CB TECHNO FICTIF'")
    f = env.get()["facts"]
    assert f["favorite"]["search"] is None                      # texte introuvable tel quel : pas de lien trompeur
    assert f["largest"]["search"] == "TECHNO FICTIF"
    env.conn.execute("UPDATE transactions SET label = label_norm WHERE op_date < '2026-02-01'")
    assert env.get()["facts"]["favorite"]["search"] is None     # la recherche n'en retrouverait qu'une partie


def test_label_reduced_to_a_reference(env):
    """normalize_label() vide un libellé fait d'une seule référence : pas de commerçant sans nom."""
    for day in range(1, 16):
        env.tx(f"2026-04-{day:02d}", -200000 - day, None, "")
    env.conn.execute("UPDATE transactions SET label = '1234567' || substr(op_date, 9) WHERE label_norm = ''")
    f = env.get()["facts"]
    assert f["favorite"]["name"] == f["costliest"]["name"] == "MARCHE FICTIF"
    assert (f["largest"]["name"], f["largest"]["search"]) == ("123456715", "123456715")


def test_largest_expense_and_busiest_day(env):
    f = env.get()["facts"]
    assert f["largest"] == {"name": "TECHNO FICTIF", "search": "TECHNO FICTIF", "amount": "900.00",
                            "date": "2026-03-07", "category": "Shopping"}
    assert f["top_day"] == {"date": "2026-03-07", "amount": "900.00", "count": 1, "recurring": "0.00"}
    env.tx("2026-04-01", -35000, "Cadeaux", "PAIEMENT CB CADEAU FICTIF")
    assert env.get()["facts"]["top_day"] == {"date": "2026-04-01", "amount": "950.00", "count": 2,
                                             "recurring": "600.00"}


def test_busiest_day_never_exceeded_by_its_recurring_share(env):
    env.tx("2026-04-01", -40000, "Logement", "PRLV SEPA LOYER FICTIF")
    env.tx("2026-04-01", 5000, "Courses", "PAIEMENT CB MARCHE FICTIF")      # remboursé le même jour
    assert env.get()["facts"]["top_day"] == {"date": "2026-04-01", "amount": "950.00", "count": 2,
                                             "recurring": "950.00"}


def test_months_extremes_use_complete_months_only(env):
    f = env.get()["facts"]
    assert f["quiet_month"] == {"month": "2026-01", "amount": "840.00"}    # mai (20 jours) ne compte pas
    assert f["busy_month"] == {"month": "2026-03", "amount": "1740.00"}
    env.drop("op_date >= '2026-02-15'")
    f = env.get()["facts"]
    assert f["quiet_month"] is None and f["busy_month"] is None            # un seul mois complet : rien à comparer


def test_days_without_spending(env):
    f = env.get()["facts"]
    assert f["no_spend"] == {"days": 128, "of": 140,
                             "streak": {"length": 20, "start": "2026-01-21", "end": "2026-02-09"}}


def test_automatic_classification(env):
    f = env.get()["facts"]
    assert (f["automatic"]["count"], f["automatic"]["operations"]) == (5, 27)
    assert f["automatic"]["ratio"] == pytest.approx(5 / 27)
    env.conn.execute("UPDATE transactions SET classified_by = 'manual' WHERE classified_by = 'rule'")
    assert env.get()["facts"]["automatic"] is None


def test_internal_transfers_are_not_expenses(env):
    source = env.tx("2026-04-15", -30000, None, "VIR INTERNE FICTIF")
    env.tx("2026-04-15", 30000, None, "VIR INTERNE FICTIF", account=2, mirror_of=source)
    s = env.get()
    assert (s["totals"]["expenses"], s["totals"]["savings"]) == ("5150.00", "800.00")
    assert s["facts"]["no_spend"]["days"] == 128


# --- Comptes ---------------------------------------------------------------------------------------

def test_accounts_scope(env):
    livret = env.get(accounts="2")
    assert livret["empty"] and livret["years"] == []             # des jambes miroir seulement
    env.tx("2026-04-30", 1500, "Salaire", "PRIME FICTIVE", account=2)
    livret = env.get(accounts="2")
    assert livret["totals"]["income"] == "15.00" and livret["totals"]["expenses"] == "0.00"
    f = livret["facts"]
    assert all(f[k] is None for k in ("favorite", "costliest", "largest", "top_day", "no_spend", "recurring",
                                      "quiet_month", "busy_month"))
    assert livret["podium"] == [] and livret["gaps"] == []
    assert env.get(accounts="999")["empty"]


def test_no_account_selected_is_empty(env):
    env.conn.commit()
    s = yearly.review(env.conn, None, [], TODAY)
    assert s["empty"] and s["years"] == [] and s["year"] == 2026 and s["totals"] is None


def test_chosen_accounts_are_read_through_the_date_index(env):
    """Avec un choix de comptes, SQLite relisait tout l'historique pour chaque mois couvert (1,4 s pour 30 000
    opérations sur dix ans, contre 0,07 s pour les comptes courants par défaut)."""
    env.conn.executemany(
        "INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents)"
        " VALUES (1, ?, ?, 'X', 'X', -100)",
        [(f"x{year}-{month}-{day}", f"{year}-{month:02d}-{day:02d}")
         for year in range(2016, 2025) for month in range(1, 13) for day in range(1, 29)])
    env.conn.commit()

    def work(accounts):
        steps = []
        env.conn.set_progress_handler(lambda: steps.append(1), 100)
        cover = yearly.Coverage(env.conn, accounts, TODAY)
        env.conn.set_progress_handler(None, 0)
        assert cover.years() == list(range(2016, 2027))
        return len(steps)

    assert work([1]) < 3 * work(None) and work([1, 2]) < 3 * work(None)


# --- Tickets de caisse -----------------------------------------------------------------------------

def add_receipt(env, number, day, status="ok", lines=()):
    rid = env.conn.execute(
        "INSERT INTO receipts(store, sha256, stored_path, origin, purchased_at, total_cents, status, imported_at)"
        " VALUES ('superu', ?, ?, 'upload', ?, 1000, ?, '2026-05-01T00:00:00+00:00')",
        (f"sha{number}", f"{number}.pdf", f"{day}T18:00:00", status)).lastrowid
    for rank, (aisle, label, cents) in enumerate(lines):
        env.conn.execute("INSERT INTO receipt_lines(receipt_id, rank, aisle_id, label, quantity, unit_cents,"
                         " amount_cents, kind) VALUES (?, ?, ?, ?, 1, ?, ?, ?)",
                         (rid, rank, aisle_id(env.conn, "superu", aisle), label, cents, cents,
                          "item" if cents > 0 else "discount"))


def test_receipts(env):
    assert env.get()["facts"]["receipts"] is None
    milk, meat = ("LAITS ET DERIVES", "LAIT FICTIF", 100), ("BOUCHERIE FRAICHE PREEMB", "POULET FICTIF", 900)
    add_receipt(env, 1, "2026-01-10", lines=[milk, milk, milk, meat])
    add_receipt(env, 2, "2026-02-10", lines=[milk, ("RAYON INCONNU", "MYSTERE FICTIF", 5000)])
    add_receipt(env, 3, "2026-03-10", lines=[meat, ("LAITS ET DERIVES", "REMISE", -50)])
    add_receipt(env, 4, "2026-03-11", lines=[milk])
    add_receipt(env, 5, "2026-03-12", status="error")
    add_receipt(env, 6, "2025-03-10", lines=[meat, meat])
    add_receipt(env, 7, "2026-05-21", lines=[meat, meat])        # après la date d'arrêt
    r = env.get()["facts"]["receipts"]
    assert r["count"] == 4
    assert r["item"] == {"label": "LAIT FICTIF", "count": 3}      # trois tickets, pas cinq lignes
    assert (r["family"]["name"], r["family"]["amount"]) == ("Viandes & poissons", "18.00")    # hors « À ranger »
    env.conn.execute("DELETE FROM receipt_lines")
    r = env.get()["facts"]["receipts"]
    assert r == {"count": 4, "item": None, "family": None}
