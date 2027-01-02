"""Justesse des analyses : période de référence, évolution mensuelle, lecture par date, prix actuel d'un abonnement,
saisie des montants, trous entre relevés (données fictives)."""
import random
from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.analytics import budget
from app.analytics.periods import Period, clip_month, month_keys, previous_period
from app.analytics.recurring import recurring
from app.analytics.totals import (ANALYSIS_FROM, UNCLASSIFIED, by_category, monthly_series, scope_clause,
                                  top_increases, totals)
from app.auth import hash_password
from app.config import Settings
from app.main import create_app
from app.store.db import connect
from app.tabs import budget as budget_tab
from app.tabs.epargne import _amount_cents

PASSWORD = "mot-de-passe-test"
H = {"X-Extranalyzer": "1"}


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    c.executescript(
        """
        INSERT INTO accounts(id,number,label,kind) VALUES (1,'A1','Courant','checking'),(2,'A2','Livret','savings'),
                                                          (3,'A3','Second courant','checking');
        INSERT INTO categories(id,name,parent_id,kind) VALUES
          (1,'Salaire',NULL,'income'),(2,'Alimentation',NULL,'expense'),(3,'Courses',2,'expense'),
          (4,'Épargne',NULL,'savings'),(5,'Loisirs',NULL,'expense'),(6,'Logement',NULL,'expense');
        """)
    yield c
    c.close()


_n = 0


def tx(conn, day, cents, cat, label="x", acc=1, mirror=None):
    global _n
    _n += 1
    return conn.execute(
        "INSERT INTO transactions(account_id,tx_key,op_date,label,label_norm,amount_cents,category_id,mirror_of) "
        "VALUES (?,?,?,?,?,?,?,?)", (acc, f"k{_n}", str(day), label, label, cents, cat, mirror)).lastrowid


def month(y, m):
    nxt = date(y + m // 12, m % 12 + 1, 1)
    return Period(date(y, m, 1), nxt - timedelta(days=1))


def months(first, count):
    """`count` mois « AAAA-MM » à partir de `first`."""
    y, m = int(first[:4]), int(first[5:]) - 1
    return [f"{y + (m + i) // 12:04d}-{(m + i) % 12 + 1:02d}" for i in range(count)]


# --- Période de référence --------------------------------------------------------------------------------

@pytest.mark.parametrize("period, expected", [
    (month(2026, 4), month(2026, 3)),
    (month(2024, 3), month(2024, 2)),                                                       # 29 jours
    (month(2025, 1), month(2024, 12)),
    (Period(date(2025, 1, 1), date(2025, 3, 31)), Period(date(2024, 10, 1), date(2024, 12, 31))),
    (Period(date(2025, 1, 1), date(2025, 12, 31)), Period(date(2024, 1, 1), date(2024, 12, 31))),
    (Period(date(2025, 3, 1), date(2025, 3, 10)), Period(date(2025, 2, 19), date(2025, 2, 28))),   # en jours
    (Period(date(2025, 1, 15), date(2025, 2, 28)), Period(date(2024, 12, 1), date(2025, 1, 14))),
])
def test_previous_period_is_a_whole_number_of_months_when_the_period_is(period, expected):
    assert previous_period(period) == expected


@pytest.mark.parametrize("period", [
    Period(date.min, date.max), Period(date.min, date.min), Period(date(1, 2, 1), date(1, 12, 31)),
    Period(date(1, 1, 5), date(1, 3, 3)), Period(date(9999, 12, 1), date.max),
])
def test_previous_period_never_leaves_the_calendar(period):
    before = previous_period(period)
    assert date.min <= before.start <= before.end <= period.start


def test_constant_rent_is_never_an_increase(conn):
    for key in months("2025-01", 24):
        tx(conn, f"{key}-01", -60000, 6, "LOYER")
    for m in range(1, 13):
        p = month(2026, m)
        assert top_increases(conn, p, previous_period(p), None) == [], m


# --- Évolution mensuelle et lecture par date --------------------------------------------------------------

def _old_series(conn, p, accounts):
    """Le calcul d'origine : totaux et catégories demandés mois par mois."""
    series = []
    for key in month_keys(p):
        mp = clip_month(p, key)
        t = totals(conn, mp, accounts)
        series.append({"month": key, "expenses": t.expenses, "income": t.income, "savings_net": t.savings_net,
                       "by_category": {name: amount for _, name, amount in
                                       by_category(conn, mp, accounts, "expense", "parent")}})
    return series


def _random_operations(conn, count=1500):
    draw = random.Random(7)
    first = date(2023, 1, 10)
    for _ in range(count):
        day = first + timedelta(days=draw.randrange(1000))
        cat = draw.choice([1, 2, 3, 4, 5, 6, None, None])
        cents = draw.randrange(1, 50000) * (1 if cat == 1 or draw.random() < 0.2 else -1)
        source = tx(conn, day, cents, cat, acc=draw.choice([1, 1, 2, 3]))
        if draw.random() < 0.1:                                 # virement interne apparié, classé ou non
            tx(conn, day, -cents, cat, acc=2, mirror=source)
    # Achat entièrement remboursé dans le mois : la catégorie reste affichée, à 0 €.
    tx(conn, "2026-02-03", -1000, 5)
    tx(conn, "2026-02-20", 1000, 5)


@pytest.mark.parametrize("accounts", [None, [1], [2], [1, 2, 3], [99], []])
@pytest.mark.parametrize("period", [Period(date(2022, 11, 1), date(2026, 3, 31)),
                                    Period(date(2024, 1, 15), date(2024, 3, 10)), month(2024, 5)])
def test_monthly_series_equals_the_month_by_month_totals(conn, accounts, period):
    _random_operations(conn)
    new, old = monthly_series(conn, period, accounts), _old_series(conn, period, accounts)
    assert new == old
    # Même ordre des catégories et mêmes décimales affichées.
    assert repr(new) == repr(old)


def test_monthly_series_reads_the_operations_once(conn):
    _random_operations(conn, 50)
    seen = []
    conn.set_trace_callback(seen.append)
    monthly_series(conn, Period(date(2023, 1, 1), date(2025, 12, 31)), None)
    conn.set_trace_callback(None)
    assert len([sql for sql in seen if "FROM transactions t" in sql]) == 1


def test_a_category_named_like_the_unclassified_line_is_added_to_it(conn):
    """Une base peut avoir une catégorie de ce nom : ni l'une ni l'autre ne doit disparaître du mois."""
    conn.execute("INSERT INTO categories(id, name, parent_id, kind) VALUES (9, ?, NULL, 'expense')", (UNCLASSIFIED,))
    tx(conn, "2025-10-03", -9607, 9)
    tx(conn, "2025-10-04", -914, None)
    [row] = monthly_series(conn, month(2025, 10), None)
    assert row["by_category"] == {UNCLASSIFIED: Decimal("105.21")}
    assert row["expenses"] == Decimal("105.21")


@pytest.mark.parametrize("accounts", [None, [1], [1, 2]])
@pytest.mark.parametrize("mirrors", [False, True])
@pytest.mark.parametrize("real_dates, index", [(False, "idx_transactions_budget_date"),
                                               (True, "idx_transactions_op_date")])
def test_scoped_queries_are_read_by_date(conn, accounts, mirrors, real_dates, index):
    """Sans statistiques, SQLite prendrait l'index des jambes miroir ou celui des comptes et relirait tout
    l'historique pour un seul mois."""
    where, params = scope_clause(month(2025, 1), accounts, include_mirrors=mirrors, real_dates=real_dates)
    plan = [row[3] for row in conn.execute(
        f"EXPLAIN QUERY PLAN SELECT SUM(t.amount_cents) {ANALYSIS_FROM} WHERE {where}", params)]
    assert any(index in step for step in plan), plan


# --- Dépenses récurrentes : prix actuel --------------------------------------------------------------------

def _subscription(conn, prices, first="2025-01", label="STREAMIX"):
    """Un prélèvement par mois ; None : pas de prélèvement."""
    for key, cents in zip(months(first, len(prices)), prices, strict=True):
        if cents is not None:
            tx(conn, f"{key}-05", -cents, 5, label)


def _recurring_of_2025(conn, until=12):
    found = recurring(conn, Period(date(2025, 1, 1), month(2025, until).end), None)
    return [(r["avg_amount"], r["months"][0], r["months"][-1], r["last_month"], r["current_amount"]) for r in found]


def test_recurring_keeps_the_latest_price_even_after_a_longer_cheaper_period(conn):
    _subscription(conn, [1349] * 8 + [1999] * 4)
    price = Decimal("19.99")
    assert _recurring_of_2025(conn) == [(price, "2025-09", "2025-12", "2025-12", price)]


def test_a_shop_visited_every_week_is_not_a_recurring_charge(conn):
    """Un total mensuel qui se ressemble ne fait pas un abonnement ; deux lignes chez le même opérateur, si."""
    for key in months("2025-01", 6):
        for day in ("03", "10", "17", "24"):
            tx(conn, f"{key}-{day}", -6000, 5, "SUPERMARCHE")
        for day in ("05", "06"):
            tx(conn, f"{key}-{day}", -999, 5, "TELEFOX FORFAIT")
    found = recurring(conn, Period(date(2025, 1, 1), date(2025, 6, 30)), None)
    assert [(r["label_norm"], r["current_amount"]) for r in found] == [("TELEFOX FORFAIT", Decimal("19.98"))]


def test_recurring_announces_a_new_price_before_it_is_established(conn):
    _subscription(conn, [1349] * 8 + [1999] * 2)
    old, new = Decimal("13.49"), Decimal("19.99")
    assert _recurring_of_2025(conn, 9) == [(old, "2025-01", "2025-08", "2025-09", new)]
    assert _recurring_of_2025(conn, 10) == [(old, "2025-01", "2025-08", "2025-10", new)]


@pytest.mark.parametrize("old, new", [(1349, 1599), (1000, 1050), (999, 1099), (2999, 3499), (1599, 1349)])
def test_current_amount_is_never_a_mix_of_two_prices(conn, old, new):
    """Une hausse modérée laisse l'ancien et le nouveau prix dans une même fenêtre à ±10 % : la moyenne n'est le prix
    d'aucun mois. Seul un premier mois plus bas peut encore passer pour un mois pas fini."""
    for since in range(1, 9):
        label = f"STREAMIX {since}"
        _subscription(conn, [old] * (12 - since) + [new] * since, label=label)
        [row] = [r for r in recurring(conn, Period(date(2025, 1, 1), date(2025, 12, 31)), None)
                 if r["label_norm"] == label]
        expected = old if since == 1 and new < 0.9 * old else new
        assert (since, row["last_month"], row["current_amount"]) == (since, "2025-12", Decimal(expected) / 100)


def test_current_amount_of_a_variable_bill_stays_its_average(conn):
    """Facture ou commerce au montant variable : un seul mois plus haut ne vaut pas nouveau tarif."""
    _subscription(conn, [8000, 7800, 8300, 7900, 8000])
    assert _recurring_of_2025(conn, 5)[0][4] == Decimal("80.00")
    tx(conn, "2025-06-05", -11000, 5, "STREAMIX")
    assert _recurring_of_2025(conn, 6)[0][3:] == ("2025-06", Decimal("80.00"))
    tx(conn, "2025-07-05", -11400, 5, "STREAMIX")               # deux mois de suite : c'est le nouveau niveau
    assert _recurring_of_2025(conn, 7)[0][3:] == ("2025-07", Decimal("112.00"))


def test_recurring_last_sequence_wins_over_an_older_longer_one(conn):
    _subscription(conn, [1000] * 7 + [None] + [2000] * 4)
    price = Decimal("20.00")
    assert _recurring_of_2025(conn) == [(price, "2025-09", "2025-12", "2025-12", price)]


def test_a_lower_last_month_may_be_unfinished(conn):
    """Deux débits par mois, dont un seul pour l'instant : ce n'est pas une baisse de prix."""
    _subscription(conn, [1000] * 6 + [500])
    [(average, _, last, last_month, current)] = _recurring_of_2025(conn, 7)
    assert (average, last, last_month, current) == (Decimal("10.00"), "2025-06", "2025-07", Decimal("10.00"))
    tx(conn, "2025-08-05", -500, 5, "STREAMIX")                 # deux mois de suite : c'en est une
    assert _recurring_of_2025(conn, 8)[0][4] == Decimal("5.00")


def test_a_single_very_high_month_is_not_a_new_price(conn):
    """Régularisation annuelle d'énergie : ce mois-là ne devient pas le prix de l'abonnement."""
    _subscription(conn, [8000] * 6 + [25000])
    [(average, _, last, last_month, current)] = _recurring_of_2025(conn, 7)
    assert (average, last, last_month, current) == (Decimal("80.00"), "2025-06", "2025-07", Decimal("80.00"))


def test_an_irregular_expense_is_not_kept_alive_by_later_months(conn):
    """Trois mois stables puis des montants quelconques : la dépense n'est plus récurrente."""
    _subscription(conn, [5000, 5000, 5000, 12000, 3000, 8000, 20000, 900])
    [(_, _, last, last_month, current)] = _recurring_of_2025(conn, 8)
    assert (last, last_month, current) == ("2025-03", "2025-03", Decimal("50.00"))
    assert budget.insights(conn, month(2025, 8), None, date(2025, 9, 3))["subscriptions"] == []


@pytest.mark.parametrize("prices, until, monthly", [
    ([1349] * 8 + [1999] * 4, 12, 1999),            # nouveau prix installé
    ([1349] * 8 + [1999], 9, 1999),                 # premier mois au nouveau prix
    ([1349] * 8 + [1999] * 2, 10, 1999),            # deuxième
    ([1349] * 8 + [1999] * 2, 11, 1999),            # le prélèvement de novembre n'est pas encore passé
    ([1349] * 8, 9, 1349),                          # celui de septembre non plus
])
def test_budget_lists_a_subscription_at_its_current_price(conn, prices, until, monthly):
    _subscription(conn, prices)
    p = month(2025, until)
    found = budget.insights(conn, p, None, p.end)
    assert [(s["label"], s["monthly"], s["yearly"]) for s in found["subscriptions"]] == [
        ("STREAMIX", monthly, 12 * monthly)]
    assert found["subscriptions_yearly"] == 12 * monthly


@pytest.mark.parametrize("prices", [[1349] * 9, [1349] * 7 + [1999] * 2, [1349] * 5 + [1999] * 4])
def test_budget_drops_a_cancelled_subscription(conn, prices):
    _subscription(conn, prices)                     # dernier prélèvement en septembre
    assert budget.insights(conn, month(2025, 12), None, date(2025, 12, 31))["subscriptions"] == []


# --- Budget : mois incomplets et données en retard -----------------------------------------------------------

def _household(conn, first, last):
    """Loyer 800 € le 1er, salaire 2 000 € le 2, courses 400 € le 20 et 5 € les 9 et 28, entre deux dates."""
    for day in (first + timedelta(days=i) for i in range((last - first).days + 1)):
        for number, cents, cat, label in ((1, -80000, 6, "LOYER"), (2, 200000, 1, "SALAIRE"), (20, -40000, 3, "DRIVE"),
                                          (9, -500, 3, "MARCHE"), (28, -500, 3, "MARCHE")):
            if day.day == number:
                tx(conn, day, cents, cat, label)


def _synced(conn, day, account=1, ignored=0):
    global _n
    _n += 1
    link = conn.execute(
        "INSERT INTO bank_links(provider, session_id, aspsp_name, aspsp_country, valid_until, status, created_at) "
        "VALUES ('enablebanking', ?, 'Banque', 'FR', '2099-01-01', 'active', '2025-01-01')", (f"s{_n}",)).lastrowid
    conn.execute("INSERT INTO external_accounts(link_id, uid, account_id, ignored, last_sync_at) "
                 "VALUES (?, ?, ?, ?, ?)", (link, f"u{_n}", account, ignored, f"{day}T06:00:00+00:00"))


def _habits(conn, today):
    return budget.suggest(conn, None, today)["history_months"]


def test_a_first_month_seen_from_its_end_is_not_an_habit(conn):
    _household(conn, date(2025, 8, 28), date(2025, 12, 3))
    s = budget.suggest(conn, None, date(2025, 12, 5))
    housing = next(c for c in s["categories"] if c["name"] == "Logement")
    assert s["history_months"] == ["2025-09", "2025-10", "2025-11"]
    assert (s["income_average"], housing["average"], housing["fixed"], housing["suggested"]) == (
        200000, 80000, True, 80000)


def test_a_first_month_seen_from_its_first_days_is_complete(conn):
    _household(conn, date(2025, 9, 2), date(2025, 12, 3))
    assert _habits(conn, date(2025, 12, 5)) == ["2025-09", "2025-10", "2025-11"]


def test_a_last_month_cut_short_is_not_an_habit(conn):
    _household(conn, date(2025, 6, 1), date(2025, 11, 10))
    today = date(2025, 12, 5)
    assert _habits(conn, today) == months("2025-06", 5)
    _synced(conn, "2025-12-04", ignored=1)                      # compte ignoré : ne prouve rien
    assert _habits(conn, today) == months("2025-06", 5)
    _synced(conn, "2025-12-04")                                 # compte à jour : la fin de novembre était calme
    assert _habits(conn, today) == months("2025-06", 6)


def test_a_quiet_end_of_month_is_complete_once_the_next_month_has_begun(conn):
    _household(conn, date(2025, 6, 1), date(2025, 11, 10))
    tx(conn, "2025-12-01", -80000, 6, "LOYER")
    assert _habits(conn, date(2025, 12, 5)) == months("2025-06", 6)


def test_partial_months_are_better_than_no_habit_at_all(conn):
    _household(conn, date(2025, 11, 15), date(2025, 12, 3))
    assert _habits(conn, date(2025, 12, 5)) == ["2025-11"]


def _budget_of_december(conn, today):
    budget.save_targets(conn, "2025-06", {2: 41000, 6: 80000}, "x")
    s = budget.summary(conn, month(2025, 12), None, today)
    return s, {r["name"]: r for r in s["rows"]}


def test_a_month_without_data_yet_is_projected_from_habits(conn):
    _household(conn, date(2025, 6, 1), date(2025, 11, 30))
    _statement(conn, 1, "2025-11-30", 0, 0)
    s, rows = _budget_of_december(conn, date(2025, 12, 23))
    assert (s["data_until"], s["data_stale"], s["in_progress"], s["days_left"]) == (date(2025, 11, 30), True, True, 9)
    # Ni loyer ni courses connus depuis le 1er : la dépense habituelle du mois entier reste à venir.
    assert (rows["Logement"]["projection"], rows["Alimentation"]["projection"]) == (80000, 41000)
    assert (s["totals"]["projection"], s["totals"]["per_day"]) == (121000, None)
    assert rows["Logement"]["expected"] is None and s["totals"]["expected"] is None      # rien à quoi le comparer


def test_late_data_are_completed_from_their_last_day(conn):
    _household(conn, date(2025, 6, 1), date(2025, 12, 10))
    s, rows = _budget_of_december(conn, date(2025, 12, 23))
    assert (s["data_until"], s["data_stale"]) == (date(2025, 12, 9), True)
    # 5 € dépensés le 9 ; d'habitude 405 € entre le 10 et la fin du mois, dont 400 le 20, pas encore vus.
    assert (rows["Alimentation"]["spent"], rows["Alimentation"]["projection"]) == (500, 41000)
    assert rows["Alimentation"]["expected"] == 500                                       # au dernier jour connu
    assert s["totals"]["projection"] == 121000 and s["totals"]["per_day"] is None


@pytest.mark.parametrize("proof", ["sync", "statement"])
def test_a_quiet_week_is_not_late_data(conn, proof):
    """Rien dépensé depuis le 9, mais le compte est suivi jusqu'à hier : ne pas ajouter de dépenses imaginaires."""
    _household(conn, date(2025, 6, 1), date(2025, 12, 10))
    if proof == "sync":
        _synced(conn, "2025-12-22")
    else:
        _statement(conn, 1, "2025-12-22", 0, 0)
    s, rows = _budget_of_december(conn, date(2025, 12, 23))
    assert (s["data_until"], s["data_stale"]) == (date(2025, 12, 22), False)
    assert (rows["Alimentation"]["projection"], rows["Alimentation"]["expected"]) == (1000, 40500)
    assert s["totals"]["per_day"] == pytest.approx((121000 - 80500) / 9)


def test_a_rejected_statement_or_a_future_operation_does_not_make_data_fresh(conn):
    _household(conn, date(2025, 6, 1), date(2025, 11, 30))
    _statement(conn, 1, "2025-12-22", 0, 0, "error")
    _synced(conn, "2025-12-22", account=2)                      # livret : hors des comptes affichés
    s, _ = _budget_of_december(conn, date(2025, 12, 23))
    assert (s["data_until"], s["data_stale"]) == (date(2025, 11, 28), True)
    tx(conn, "2026-01-15", -100, 5)
    s, _ = _budget_of_december(conn, date(2025, 12, 23))
    assert (s["data_until"], s["data_stale"]) == (date(2025, 12, 23), False)


def test_a_finished_period_is_never_stale(conn):
    _household(conn, date(2025, 6, 1), date(2025, 9, 30))
    s = budget.summary(conn, month(2025, 9), None, date(2025, 12, 23))
    assert (s["data_until"], s["data_stale"], s["in_progress"]) == (date(2025, 9, 28), False, False)
    empty = budget.summary(conn, month(2025, 12), [], date(2025, 12, 23))
    assert (empty["data_until"], empty["data_stale"]) == (None, False)


# --- API : prix actuel, montants saisis, relevés manquants --------------------------------------------------

@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setattr(budget_tab, "_today", lambda: date(2025, 12, 31))
    settings = Settings(data_dir=tmp_path / "data", password_hash=hash_password(PASSWORD), max_upload_mb=1)
    client = TestClient(create_app(settings))
    assert client.post("/api/login", json={"password": PASSWORD}, headers=H).status_code == 200
    c = connect(settings.data_dir / "extranalyzer.db")
    c.execute("INSERT INTO accounts(id, number, label, kind) VALUES (1, '00012345678901', 'Courant fictif', "
              "'checking'), (2, '00098765432109', 'Livret fictif', 'savings')")
    c.commit()
    yield client, c
    c.close()


def test_overview_gives_the_current_amount_of_a_recurring_expense(web):
    client, conn = web
    _subscription(conn, [1349] * 8 + [1999] * 2)
    conn.commit()
    r = client.get("/api/tabs/overview/summary", params={"start": "2025-01-01", "end": "2025-10-31"})
    [row] = r.json()["recurring"]
    assert (row["avg_amount"], row["current_amount"], row["last_month"]) == ("13.49", "19.99", "2025-10")


def test_budget_summary_says_how_recent_the_data_are(web):
    client, conn = web
    tx(conn, "2025-12-02", -1000, None)
    conn.commit()
    s = client.get("/api/tabs/budget/summary", params={"start": "2025-12-01", "end": "2025-12-31"}).json()
    assert (s["today"], s["data_until"], s["data_stale"]) == ("2025-12-31", "2025-12-02", True)


@pytest.mark.parametrize("raw", ["1.500", "2.000", "1.234", "1.234.567", "1,234", "1,500", "1,200.00", "1.20,00",
                                 "12,5,0", "1.2.3", "-5", "1e3", "1_000", "٣", "abc", ".", ",", "Infinity", "NaN"])
def test_ambiguous_or_invalid_amounts_are_refused_everywhere(web, raw):
    client, conn = web
    category = conn.execute("SELECT id FROM categories WHERE name = 'Courses' AND parent_id IS NULL").fetchone()[0]
    r = client.put("/api/tabs/budget/targets", headers=H, json={
        "from_month": "2025-01", "targets": [{"category_id": category, "amount": raw}]})
    assert r.status_code == 422 and "invalide" in r.json()["detail"], r.text
    assert conn.execute("SELECT COUNT(*) FROM budget_targets").fetchone() == (0,)
    for field in ("income", "savings"):
        r = client.get("/api/tabs/budget/suggest", params={field: raw})
        assert r.status_code == 422 and "invalide" in r.json()["detail"], r.text
    with pytest.raises(HTTPException) as refused:
        _amount_cents(raw)
    assert refused.value.status_code == 422


@pytest.mark.parametrize("raw, cents", [
    ("1.200,00", 120000), ("1 200,00", 120000), ("1\u202f200\xa0€", 120000), ("1500", 150000), ("350.5", 35050),
    ("350,50", 35050), ("350,5", 35050), ("350,", 35000), (",50", 50), ("0", 0), ("1.234.567,89", 123456789)])
def test_french_amounts_are_read_the_same_way_everywhere(raw, cents):
    assert _amount_cents(raw) == cents
    if cents <= 100_000_000:
        assert budget_tab._cents(raw) == cents


def test_amount_bounds_stay_those_of_each_tab():
    assert budget_tab._cents("1000000") == 100_000_000 and _amount_cents("100000000") == 10_000_000_000
    for read, raw in ((budget_tab._cents, "1000000,01"), (_amount_cents, "100000000,01")):
        with pytest.raises(HTTPException):
            read(raw)
    assert budget_tab._cents("  ") is None and budget_tab._cents(None) is None


def _statement(conn, account, day, opening, closing, status="ok"):
    global _n
    _n += 1
    document = conn.execute("INSERT INTO documents(sha256, filename, stored_path, parser, statement_date, imported_at)"
                            " VALUES (?, 'f.pdf', 'p', 'x', ?, '2025-01-01')", (f"sha{_n}", day)).lastrowid
    return conn.execute(
        "INSERT INTO sections(document_id, account_id, statement_date, opening_cents, closing_cents, gap_cents, status,"
        " content_hash) VALUES (?, ?, ?, ?, ?, 0, ?, 'h')",
        (document, account, day, opening, closing, status)).lastrowid


def _gaps(web):
    client, conn = web
    conn.commit()
    r = client.get("/api/tabs/releves/list")
    assert r.status_code == 200 and "12345678901" not in r.text
    return r.json()["continuity_gaps"]


def test_a_missing_statement_is_reported(web):
    conn = web[1]
    _statement(conn, 1, "2025-02-28", 100000, 90000)
    april = _statement(conn, 1, "2025-04-30", 30000, 20000)
    _statement(conn, 2, "2025-01-31", 500, 500)                 # autre compte, sans mouvement : rien à signaler
    _statement(conn, 2, "2025-04-30", 500, 700)
    assert _gaps(web) == [{
        "section_id": april, "account_label": "Courant fictif", "number_tail": "8901", "previous_date": "2025-02-28",
        "statement_date": "2025-04-30", "gap": "-600.00", "missing_months": ["2025-03"], "pending_dates": []}]


def test_consecutive_statements_have_no_gap(web):
    conn = web[1]
    _statement(conn, 1, "2025-03-31", 90000, 30000)             # importés dans le désordre
    _statement(conn, 1, "2025-02-28", 100000, 90000)
    _statement(conn, 1, "2025-04-30", 30000, 20000)
    assert _gaps(web) == []


def test_a_hole_filled_by_synchronised_operations_is_not_a_gap(web):
    conn = web[1]
    _statement(conn, 1, "2025-02-28", 100000, 90000)
    _statement(conn, 1, "2025-04-30", 30000, 20000)
    tx(conn, "2025-02-28", -777, None)                          # déjà dans la clôture de février
    tx(conn, "2025-03-05", -50000, None)
    assert [g["gap"] for g in _gaps(web)] == ["-100.00"]        # il reste 100 € inexpliqués
    tx(conn, "2025-03-20", -10000, None)
    assert _gaps(web) == []


def test_a_statement_waiting_for_a_decision_is_not_called_missing(web):
    conn = web[1]
    _statement(conn, 1, "2025-01-31", 100000, 90000)
    _statement(conn, 1, "2025-03-31", 90000, 45000, "conflict")
    _statement(conn, 1, "2025-04-30", 30000, 20000)
    [gap] = _gaps(web)
    assert (gap["missing_months"], gap["pending_dates"]) == (["2025-02"], ["2025-03-31"])


def test_unknown_balances_are_never_compared(web):
    conn = web[1]
    _statement(conn, 1, "2025-01-31", 100000, 90000)
    _statement(conn, 1, "2025-02-28", None, None)               # rien ne dit où en est le compte après février
    _statement(conn, 1, "2025-03-31", 30000, 20000)
    _statement(conn, 1, "2025-04-30", None, 15000)
    _statement(conn, 1, "2025-05-31", 15000, 10000)
    assert _gaps(web) == []
