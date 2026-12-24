"""Onglet Abonnements : prélèvements réguliers, échéances à venir et alertes (données fictives)."""
import calendar
import random
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.analytics import subscriptions as subs
from app.auth import hash_password
from app.config import Settings
from app.main import create_app
from app.store.db import connect
from app.tabs import abonnements as tab
from app.tabs.registry import load_tab

PASSWORD = "mot-de-passe-test"
H = {"X-Extranalyzer": "1"}
TODAY = date(2025, 6, 20)                    # un vendredi


class Env:
    def __init__(self, client, conn, monkeypatch):
        self.client, self.conn, self.monkeypatch, self.n = client, conn, monkeypatch, 0
        self.cat = {(f"{p}/{n}" if p else n): i for i, n, p in conn.execute(
            "SELECT c.id, c.name, p.name FROM categories c LEFT JOIN categories p ON p.id = c.parent_id")}
        for number, label, kind in (("00000000001", "Courant fictif", "checking"),
                                    ("00000000002", "Livret fictif", "savings"),
                                    ("00000000003", "Commun fictif", "checking")):
            conn.execute("INSERT INTO accounts(number, label, kind) VALUES (?, ?, ?)", (number, label, kind))

    def at(self, today):
        self.monkeypatch.setattr(tab, "_today", lambda: today)

    def tx(self, day, cents, label, category=None, account=1, mirror_of=None):
        self.n += 1
        return self.conn.execute(
            "INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents, category_id,"
            " mirror_of) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (account, f"k{self.n}", str(day), label, label, cents, self.cat[category] if category else None,
             mirror_of)).lastrowid

    def monthly(self, label, dom, amounts, category=None, last=(2025, 6), **kw):
        """Une opération par mois au jour `dom` (ramené au dernier jour des mois courts), jusqu'au mois `last`."""
        for back, cents in enumerate(reversed(amounts)):
            y, m = divmod(last[0] * 12 + last[1] - 1 - back, 12)
            self.tx(date(y, m + 1, min(dom, calendar.monthrange(y, m + 1)[1])), cents, label, category, **kw)

    def seen(self, day=TODAY, account=1):
        """Un achat quelconque : le compte est à jour à cette date, et ouvert depuis deux ans."""
        self.tx(day, -100, f"PAIEMENT CB JOUR {day}", account=account)
        self.tx(TODAY - timedelta(days=720), -100, "PAIEMENT CB OUVERTURE", account=account)

    def get(self, **params):
        self.conn.commit()
        r = self.client.get("/api/tabs/abonnements/summary", params=params)
        assert r.status_code == 200, r.text
        return r.json()


@pytest.fixture
def env(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path / "data", password_hash=hash_password(PASSWORD), max_upload_mb=1)
    client = TestClient(create_app(settings, ["abonnements"]))
    assert client.post("/api/login", json={"password": PASSWORD}, headers=H).status_code == 200
    conn = connect(settings.data_dir / "extranalyzer.db")
    e = Env(client, conn, monkeypatch)
    e.at(TODAY)
    yield e
    conn.close()


def every(data):
    return {s["label"]: s for s in data["subscriptions"] + data["charges"]}


def alerts(data, kind):
    return [a for a in data["alerts"] if a["type"] == kind]


# --- Contrat ------------------------------------------------------------------------------------

def test_tab_declaration():
    t = load_tab("abonnements")
    assert (t.title, t.order, t.group) == ("Abonnements", 16, "suivi")


def test_empty_database(env):
    env.conn.execute("DELETE FROM accounts")
    data = env.get()
    assert data["subscriptions"] == data["charges"] == data["alerts"] == []
    assert data["upcoming"]["items"] == data["upcoming"]["income"]["items"] == []
    assert data["upcoming"]["total"] == data["upcoming"]["month_total"] == "0.00"
    assert data["totals"]["subscriptions"] == {"active": 0, "late": 0, "monthly": "0.00", "yearly": "0.00"}
    assert data["coverage"] == []
    assert data["period"] == {"start": "2023-06-20", "end": "2025-06-20"}


def test_requires_login(env):
    assert TestClient(env.client.app).get("/api/tabs/abonnements/summary").status_code == 401


def test_bad_accounts(env):
    assert env.client.get("/api/tabs/abonnements/summary", params={"accounts": "1;2"}).status_code == 422


def test_accounts_scope(env):
    env.monthly("PRLV SEPA MUSICALI", 5, [-1099] * 6)
    env.monthly("PRLV SEPA COMMUN", 5, [-2000] * 6, account=3)
    env.monthly("PRLV SEPA SUR LIVRET", 5, [-3000] * 6, account=2)
    assert set(every(env.get())) == {"PRLV SEPA MUSICALI", "PRLV SEPA COMMUN"}      # comptes courants par défaut
    only = env.get(accounts="3")
    assert set(every(only)) == {"PRLV SEPA COMMUN"}
    assert every(only)["PRLV SEPA COMMUN"]["account"] == "Commun fictif ••0003"
    none = subs.summary(env.conn, [], TODAY)
    assert none["subscriptions"] == none["charges"] == none["alerts"] == none["coverage"] == []


# --- Détection ----------------------------------------------------------------------------------

def test_monthly_subscription(env):
    env.monthly("PRLV SEPA MUSICALI", 5, [-1099] * 8, "Factures & abonnements/Streaming")
    env.seen()
    data = env.get()
    s = every(data)["PRLV SEPA MUSICALI"]
    assert (s["name"], s["cadence"], s["status"], s["variable"]) == ("MUSICALI", "monthly", "active", False)
    assert (s["last_amount"], s["amount"], s["monthly"], s["yearly"]) == ("10.99", "10.99", "10.99", "131.88")
    assert (s["first_date"], s["last_date"], s["next_date"]) == ("2024-11-05", "2025-06-05", "2025-07-05")
    assert (s["category"], s["count"], s["account"]) == ("Streaming", 8, "Courant fictif ••0001")
    assert s["history"][-1] == {"date": "2025-06-05", "amount": "10.99"} and len(s["history"]) == 8
    assert data["totals"]["subscriptions"] == {"active": 1, "late": 0, "monthly": "10.99", "yearly": "131.88"}
    assert data["alerts"] == []


def test_history_keeps_twelve_last_payments(env):
    env.monthly("PRLV SEPA MUSICALI", 5, [-1099] * 20)
    s = every(env.get())["PRLV SEPA MUSICALI"]
    assert s["count"] == 20 and len(s["history"]) == 12 and s["history"][0]["date"] == "2024-07-05"


def test_two_occurrences_are_not_enough_for_a_monthly_one(env):
    env.monthly("PRLV SEPA MUSICALI", 5, [-1099] * 2)
    assert every(env.get()) == {}


def test_price_increase_does_not_break_detection(env):
    env.monthly("PRLV SEPA STREAMFLIX", 18, [-1349] * 6 + [-1599] * 3)
    env.monthly("PRLV SEPA DEUX HAUSSES", 3, [-1000] * 7 + [-1200] * 7 + [-1500] * 2)
    env.seen()
    data = env.get()
    s = every(data)["PRLV SEPA STREAMFLIX"]
    assert (s["count"], s["last_amount"], s["variable"], s["yearly"]) == (9, "15.99", False, "191.88")
    a = next(a for a in alerts(data, "price_increase") if a["name"] == "STREAMFLIX")
    assert (a["old_amount"], a["new_amount"], a["extra_yearly"]) == ("13.49", "15.99", "30.00")
    assert (a["date"], a["transaction"]["op_date"], a["transaction"]["amount"]) == \
        ("2025-04-18", "2025-04-18", "-15.99")
    assert a["level"] == "warn" and "STREAMFLIX" in a["title"]
    two = next(a for a in alerts(data, "price_increase") if a["name"] == "DEUX HAUSSES")
    assert (two["old_amount"], two["new_amount"]) == ("12.00", "15.00")      # la dernière hausse seulement


def test_old_increase_and_decrease_are_not_alerts(env):
    env.monthly("PRLV SEPA ANCIENNE", 5, [-1000] * 3 + [-1200] * 8)
    env.monthly("PRLV SEPA BAISSE", 6, [-3000] * 8 + [-2500] * 2)
    env.seen()
    data = env.get()
    assert set(every(data)) == {"PRLV SEPA ANCIENNE", "PRLV SEPA BAISSE"}
    assert alerts(data, "price_increase") == []


def test_one_off_amount_is_not_a_price_increase(env):
    env.monthly("PRLV SEPA ZEDMOBILE", 5, [-1199] * 9 + [-9800])
    env.seen()
    data = env.get()
    s = every(data)["PRLV SEPA ZEDMOBILE"]
    assert (s["last_amount"], s["amount"]) == ("98.00", "11.99")             # la suite est estimée au prix habituel
    assert alerts(data, "price_increase") == []
    assert len(alerts(data, "unusual")) == 1


def test_isolated_amount_does_not_hide_a_price_increase(env):
    """Un mois hors forfait, puis une vraie hausse : l'estimation suit le nouveau tarif."""
    env.monthly("PRLV SEPA ZEDMOBILE", 5, [-1199] * 6 + [-9800] + [-1199] * 3 + [-1499] * 2)
    env.seen()
    data = env.get()
    s = every(data)["PRLV SEPA ZEDMOBILE"]
    assert (s["variable"], s["amount"], s["yearly"], s["count"]) == (False, "14.99", "179.88", 12)
    [a] = alerts(data, "price_increase")
    assert (a["old_amount"], a["new_amount"], a["date"]) == ("11.99", "14.99", "2025-05-05")


def test_back_to_the_usual_price_is_not_an_increase(env):
    env.monthly("PRLV SEPA PROMO", 5, [-2000] * 6 + [-1000] + [-2000] * 2)
    env.monthly("PRLV SEPA PROMO LONGUE", 6, [-2000] * 6 + [-1000] * 2 + [-2000] * 2)
    env.seen()
    data = env.get()
    assert {s["amount"] for s in data["subscriptions"]} == {"20.00"} and alerts(data, "price_increase") == []


def test_weekends_and_short_months(env):
    """Prélevé le 31, reporté au lundi suivant si c'est un week-end."""
    y, m = 2024, 5
    for _ in range(13):
        d = date(y, m, calendar.monthrange(y, m)[1])
        env.tx(d + timedelta(days=(7 - d.weekday()) % 7 if d.weekday() >= 5 else 0), -2990, "PRLV SEPA FORMA SPORT")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    s = every(env.get())["PRLV SEPA FORMA SPORT"]
    assert (s["cadence"], s["count"], s["status"]) == ("monthly", 13, "active")
    assert "2025-06-29" <= s["next_date"] <= "2025-07-02"


def test_weekly_quarterly_and_yearly(env):
    for i in range(10):
        env.tx(date(2025, 6, 18) - timedelta(days=7 * i), -1200, "PRLV SEPA PANIER HEBDO")
    for month in ("2024-08", "2024-11", "2025-02", "2025-05"):
        env.tx(f"{month}-12", -9000, "PRLV SEPA MUTUELLE", "Santé")
    env.tx("2024-03-10", -4900, "PRLV SEPA CLUB ANNUEL")
    env.tx("2025-03-11", -5200, "PRLV SEPA CLUB ANNUEL")
    env.tx("2024-02-10", -4900, "PRLV SEPA SANS RAPPORT")
    env.tx("2025-02-11", -52000, "PRLV SEPA SANS RAPPORT")                   # montants trop éloignés pour l'annuel
    found = every(env.get())
    assert {k: v["cadence"] for k, v in found.items()} == {
        "PRLV SEPA PANIER HEBDO": "weekly", "PRLV SEPA MUTUELLE": "quarterly", "PRLV SEPA CLUB ANNUEL": "yearly"}
    weekly, quarterly, yearly = (
        found[label] for label in ("PRLV SEPA PANIER HEBDO", "PRLV SEPA MUTUELLE", "PRLV SEPA CLUB ANNUEL"))
    assert (weekly["yearly"], weekly["monthly"], weekly["next_date"]) == ("624.00", "52.00", "2025-06-25")
    assert (quarterly["yearly"], quarterly["monthly"], quarterly["next_date"]) == ("360.00", "30.00", "2025-08-12")
    assert (yearly["yearly"], yearly["monthly"], yearly["next_date"]) == ("52.00", "4.33", "2026-03-11")


def test_variable_energy_bill(env):
    amounts = [6200, 7700, 7100, 5200, 4800, 6300, 7600, 6900, 5600, 5000, 6100]
    env.monthly("PRLV SEPA LUMEN ELECTRICITE", 12, [-a for a in amounts], "Factures & abonnements/Énergie")
    env.seen()
    data = env.get()
    s = {x["label"]: x for x in data["charges"]}["PRLV SEPA LUMEN ELECTRICITE"]
    assert s["variable"] and s["last_amount"] == "61.00" and s["amount"] == "62.00"    # médiane des 6 derniers
    assert data["alerts"] == []


def test_extra_bill_does_not_hide_the_monthly_one(env):
    env.monthly("PRLV SEPA LUMEN ELECTRICITE", 12, [-6200, -6500, -6300, -6000, -6400, -6100, -6300])
    env.tx("2025-03-27", -21000, "PRLV SEPA LUMEN ELECTRICITE")              # régularisation annuelle
    s = every(env.get())["PRLV SEPA LUMEN ELECTRICITE"]
    assert (s["cadence"], s["count"]) == ("monthly", 7)


def test_missed_month_and_double_payment_do_not_break_detection(env):
    env.monthly("PRLV SEPA MUSICALI", 5, [-1099] * 6)
    env.monthly("PRLV SEPA MUSICALI", 5, [-1099] * 5, last=(2024, 11))       # rien en décembre
    env.tx("2025-04-06", -1099, "PRLV SEPA MUSICALI")                        # prélevé deux fois en avril
    data = env.get()
    s = every(data)["PRLV SEPA MUSICALI"]
    assert (s["cadence"], s["count"], s["last_amount"]) == ("monthly", 11, "10.99")
    assert len(alerts(data, "duplicate")) == 1


def test_two_subscriptions_under_one_label(env):
    env.monthly("PRLV SEPA ZEDTEL", 4, [-2999] * 6 + [-3199] * 2)
    env.monthly("PRLV SEPA ZEDTEL", 19, [-1199] * 8)
    for day, cents in (("2024-12-24", 3310), ("2025-02-09", 780), ("2025-05-27", 12900)):   # achats ponctuels
        env.tx(day, -cents, "PRLV SEPA ZEDTEL")
    env.seen()
    data = env.get()
    found = sorted((s["last_amount"], s["count"]) for s in data["subscriptions"])
    assert found == [("11.99", 8), ("31.99", 8)]
    assert len({s["id"] for s in data["subscriptions"]}) == 2
    assert [(a["old_amount"], a["new_amount"]) for a in alerts(data, "price_increase")] == [("29.99", "31.99")]


def test_card_subscription_in_foreign_currency(env):
    env.monthly("PAIEMENT CB ASSISTANT.EXAMPLE", 9, [-1832, -1851, -1790, -1804, -1866, -1840])
    assert every(env.get())["PAIEMENT CB ASSISTANT.EXAMPLE"]["cadence"] == "monthly"


def test_savings_and_mirrors_are_left_out(env):
    env.monthly("VIR VERS LIVRET", 5, [-20000] * 6, "Épargne/Livret Bleu")
    source = env.tx("2025-01-02", 100, "SOURCE")
    env.monthly("PRLV SEPA JAMBE MIROIR", 6, [-5000] * 6, mirror_of=source)
    assert every(env.get()) == {}


# --- Ce qui ne doit pas être détecté --------------------------------------------------------------

def test_irregular_card_purchases_are_not_subscriptions(env):
    """Boulangerie, courses, essence, café à prix fixe, cinéma : 60 tirages, aucun faux abonnement."""
    rng = random.Random(4)
    start = TODAY - timedelta(days=729)
    for draw in range(60):
        env.conn.execute("DELETE FROM transactions")
        for label, per_month, amounts in (
                ("PAIEMENT CB BOULANGERIE", 9, [110, 110, 120, 230, 340, 480]),
                ("PAIEMENT CB SUPERMARCHE", 5, range(1800, 9500)),
                ("PAIEMENT CB STATION", 1.8, range(3500, 7200)),
                ("PAIEMENT CB CAFE", 3, [150, 300]),
                ("PAIEMENT CB CINEMA", 1, [780, 1560]),
                ("PAIEMENT CB COIFFEUR", 0.7, [2500]),
                ("PAIEMENT CB RESTO", 0.3, range(1500, 5000)),
                ("PAIEMENT CB FLEURISTE", 0.12, range(1500, 6500))):
            for _ in range(int(per_month * 24)):
                env.tx(start + timedelta(days=rng.randrange(730)), -rng.choice(amounts), label)
        found = subs.summary(env.conn, None, TODAY)
        names = {s["label"] for s in found["subscriptions"] + found["charges"]}
        assert names <= {"PAIEMENT CB COIFFEUR"}, draw     # un rendez-vous mensuel à prix fixe peut y ressembler


def test_weekly_shopping_and_daily_bread_are_not_subscriptions(env):
    rng = random.Random(1)
    for i in range(50):                                                        # chaque samedi, montants variables
        env.tx(date(2025, 6, 14) - timedelta(days=7 * i), -rng.randint(6000, 12000), "PAIEMENT CB SUPERMARCHE")
    for i in range(300):                                                       # une baguette presque chaque jour
        if rng.random() < 0.8:
            env.tx(TODAY - timedelta(days=i), -120, "PAIEMENT CB BOULANGERIE")
    env.monthly("RETRAIT DAB", 5, [-5000] * 10)                                # un retrait n'est pas un abonnement
    data = env.get()
    assert every(data) == {} and data["alerts"] == []


# --- Statuts et échéances -------------------------------------------------------------------------

def test_status_late_then_ended(env):
    env.monthly("PRLV SEPA EN RETARD", 5, [-1000] * 6, last=(2025, 5))
    env.monthly("PRLV SEPA RESILIE", 5, [-2000] * 6, last=(2025, 2))
    env.monthly("PRLV SEPA ATTENDU", 17, [-3000] * 6, last=(2025, 5))          # prévu il y a trois jours : patience
    env.seen()
    data = env.get()
    found = every(data)
    assert {k: v["status"] for k, v in found.items()} == {
        "PRLV SEPA EN RETARD": "late", "PRLV SEPA RESILIE": "ended", "PRLV SEPA ATTENDU": "active"}
    assert found["PRLV SEPA RESILIE"]["next_date"] is None
    assert data["totals"]["subscriptions"] == {"active": 2, "late": 1, "monthly": "40.00", "yearly": "480.00"}
    [a] = alerts(data, "missing")
    assert (a["name"], a["expected_date"], a["last_date"], a["amount"], a["days_late"]) == \
        ("EN RETARD", "2025-06-05", "2025-05-05", "10.00", 15)
    assert a["transaction"]["op_date"] == "2025-05-05"
    assert [(u["name"], u["date"], u["days"], u["overdue"]) for u in data["upcoming"]["items"]] == [
        ("ATTENDU", "2025-06-17", -3, True), ("ATTENDU", "2025-07-17", 27, False)]


def test_old_statements_do_not_raise_false_late_alerts(env):
    """Dernier relevé importé fin avril : rien ne dit que mai et juin n'ont pas été prélevés."""
    env.monthly("PRLV SEPA MUSICALI", 5, [-1099] * 8, last=(2025, 4))
    env.seen(date(2025, 4, 30))
    data = env.get()
    s = every(data)["PRLV SEPA MUSICALI"]
    assert (s["status"], s["next_date"]) == ("active", "2025-07-05")
    assert data["alerts"] == []
    assert data["coverage"] == [{"account": "Courant fictif ••0001", "until": "2025-04-30"}]


def test_coverage_is_given_for_each_account(env):
    """Un compte à jour ne cache pas l'autre, dont les derniers relevés manquent."""
    env.monthly("PRLV SEPA MUSICALI", 5, [-1099] * 8)
    env.monthly("PRLV SEPA COMMUN", 5, [-2000] * 8, account=3, last=(2025, 4))
    env.seen()
    data = env.get()
    assert [s["status"] for s in data["subscriptions"]] == ["active", "active"]
    assert data["coverage"] == [{"account": "Commun fictif ••0003", "until": "2025-04-05"},
                                {"account": "Courant fictif ••0001", "until": "2025-06-20"}]


def test_abandoned_account_does_not_count_twice(env):
    """Changement de banque il y a huit mois : l'abonnement se poursuit sur le nouveau compte seulement."""
    env.monthly("PRLV SEPA STREAMFLIX", 5, [-1000] * 12, last=(2024, 10))
    env.monthly("PRLV SEPA STREAMFLIX", 5, [-1000] * 8, account=3)
    env.seen(account=3)
    data = env.get()
    assert {s["account"]: s["status"] for s in data["subscriptions"]} == {
        "Courant fictif ••0001": "ended", "Commun fictif ••0003": "active"}
    assert data["totals"]["subscriptions"]["monthly"] == "10.00"
    assert [u["date"] for u in data["upcoming"]["items"]] == ["2025-07-05"]
    assert alerts(data, "missing") == [] and [c["account"] for c in data["coverage"]] == ["Commun fictif ••0003"]


def test_quiet_account_with_one_yearly_payment_gets_some_patience(env):
    """Un compte qui ne sert qu'à une échéance annuelle n'est pas « abandonné » le lendemain de la date prévue."""
    for day in ("2023-06-15", "2024-06-15"):
        env.tx(day, -4900, "PRLV SEPA CLUB ANNUEL", account=3)
    env.seen()
    assert every(env.get())["PRLV SEPA CLUB ANNUEL"]["status"] == "active"
    env.at(TODAY + timedelta(days=25))
    env.seen(TODAY + timedelta(days=25))
    assert every(env.get())["PRLV SEPA CLUB ANNUEL"]["status"] == "ended"


def test_statement_date_covers_a_quiet_account(env):
    """Le compte n'a plus aucune opération, mais un relevé plus récent le prouve : c'est bien terminé."""
    env.monthly("PRLV SEPA MUSICALI", 5, [-1099] * 8, last=(2025, 1))
    doc = env.conn.execute("INSERT INTO documents(sha256, stored_path, parser, imported_at) "
                           "VALUES ('x', 'x.pdf', 'demo', '2025-06-01')").lastrowid
    env.conn.execute("INSERT INTO sections(document_id, account_id, statement_date, gap_cents, status, content_hash) "
                     "VALUES (?, 1, '2025-05-31', 0, 'ok', 'h')", (doc,))
    data = env.get()
    assert every(data)["PRLV SEPA MUSICALI"]["status"] == "ended"


def test_upcoming_thirty_days(env):
    env.monthly("PRLV SEPA FIN DE MOIS", 28, [-3000] * 6, last=(2025, 5))
    env.monthly("PRLV SEPA LOYER", 5, [-60000] * 6, "Logement")
    env.monthly("PRLV SEPA LOINTAIN", 21, [-700] * 6, last=(2025, 5))
    for i in range(8):
        env.tx(date(2025, 6, 18) - timedelta(days=7 * i), -1000, "PRLV SEPA PANIER HEBDO")
    env.tx("2024-08-30", -9900, "PRLV SEPA HORS FENETRE")
    env.tx("2023-08-30", -9900, "PRLV SEPA HORS FENETRE")
    env.monthly("VIR SEPA SOCIETE ORION SALAIRE", 27, [218000, 218000, 224000, 224000, 231000], "Revenus/Salaire",
                last=(2025, 5))
    env.seen()
    data = env.get()
    up = data["upcoming"]
    assert (up["until"], up["month_end"]) == ("2025-07-20", "2025-06-30")
    assert [(u["date"], u["days"], u["name"], u["amount"], u["kind"]) for u in up["items"]] == [
        ("2025-06-21", 1, "LOINTAIN", "7.00", "subscription"),
        ("2025-06-25", 5, "PANIER HEBDO", "10.00", "subscription"),
        ("2025-06-28", 8, "FIN DE MOIS", "30.00", "subscription"),
        ("2025-07-02", 12, "PANIER HEBDO", "10.00", "subscription"),
        ("2025-07-05", 15, "LOYER", "600.00", "charge"),
        ("2025-07-09", 19, "PANIER HEBDO", "10.00", "subscription"),
        ("2025-07-16", 26, "PANIER HEBDO", "10.00", "subscription")]
    assert (up["month_total"], up["total"]) == ("47.00", "677.00")
    [pay] = up["income"]["items"]
    assert (pay["name"], pay["date"], pay["amount"], pay["variable"]) == \
        ("SOCIETE ORION SALAIRE", "2025-06-27", "2240.00", True)
    assert (up["income"]["month_total"], up["income"]["total"]) == ("2240.00", "2240.00")
    assert "SOCIETE ORION SALAIRE" not in {s["name"] for s in data["subscriptions"] + data["charges"]}


def test_a_short_february_does_not_bring_the_next_payment_forward(env):
    """Loyer du 30, vu le 26 février : l'échéance du 28 est suivie de celle du 30 mars, pas du 28."""
    env.at(date(2026, 2, 26))
    env.monthly("PRLV SEPA LOYER", 30, [-80000] * 6, "Logement", last=(2026, 1))
    env.seen(date(2026, 2, 26))
    up = env.get()["upcoming"]
    assert ([u["date"] for u in up["items"]], up["total"]) == (["2026-02-28"], "800.00")


@pytest.mark.parametrize("today, dates", [
    (date(2026, 2, 26), ["2026-02-28"]),            # le 31 mars, et non le 28
    (date(2026, 4, 30), []),                        # le 31 mai : dans 31 jours
    (date(2026, 5, 1), ["2026-05-31"]),
    (date(2026, 6, 30), []),
])
def test_payment_on_the_last_day_of_the_month(env, today, dates):
    """Loyer du 31, prélevé le dernier jour des mois plus courts."""
    env.at(today)
    done = today if today.day == calendar.monthrange(today.year, today.month)[1] else today.replace(day=1) - timedelta(1)
    env.monthly("PRLV SEPA LOYER", 31, [-120000] * 6, "Logement", last=(done.year, done.month))
    env.seen(today)
    up = env.get()["upcoming"]
    assert ([u["date"] for u in up["items"]], up["total"]) == (dates, f"{1200 * len(dates)}.00")


@pytest.mark.parametrize("counts, monthly, doubled", [
    ([1] * 14 + [2] * 3, "39.98", 0),               # deuxième ligne ajoutée : trois échéances en font la règle
    ([1] * 14 + [2] * 2, "19.99", 1),               # peut encore être un débit en double
    ([2] * 12, "39.98", 0),
    ([2] * 12 + [1] * 3, "19.99", 0),               # deuxième ligne résiliée
])
def test_second_line_at_the_same_price(env, counts, monthly, doubled):
    for line in range(2):
        for back, count in enumerate(reversed(counts)):
            if count > line:
                y, m = divmod(2025 * 12 + 5 - back, 12)
                env.tx(date(y, m + 1, 8), -1999, "PRLV SEPA MOBILE FICTIF")
    env.seen()
    data = env.get()
    assert every(data)["PRLV SEPA MOBILE FICTIF"]["monthly"] == monthly
    assert bool(alerts(data, "duplicate")) == bool(doubled)


def test_refunds_are_not_income(env):
    env.monthly("VIR MUTUELLE REMBOURSEMENT", 5, [1500] * 6, "Santé")
    env.monthly("VIR DE LIVRET", 6, [5000] * 6, "Épargne/Livret Bleu")
    assert env.get()["upcoming"]["income"]["items"] == []


# --- Alertes ----------------------------------------------------------------------------------------

def test_duplicate_charges(env):
    env.tx("2025-06-09", -8990, "PAIEMENT CB TECHNO SHOP")
    second = env.tx("2025-06-11", -8990, "PAIEMENT CB TECHNO SHOP")
    env.tx("2025-05-01", -499, "PAIEMENT CB PETIT")                           # moins de 5 €
    env.tx("2025-05-01", -499, "PAIEMENT CB PETIT")
    env.tx("2025-05-01", -2000, "PAIEMENT CB ECARTE")                         # quatre jours d'écart
    env.tx("2025-05-05", -2000, "PAIEMENT CB ECARTE")
    env.tx("2025-05-01", -3000, "PAIEMENT CB AUTRE COMPTE")
    env.tx("2025-05-01", -3000, "PAIEMENT CB AUTRE COMPTE", account=3)
    env.tx("2025-03-01", -4000, "PAIEMENT CB TROP ANCIEN")
    env.tx("2025-03-01", -4000, "PAIEMENT CB TROP ANCIEN")
    for day in ("2025-02-03", "2025-03-10", "2025-04-14", "2025-06-02"):       # deux tickets à chaque fois : habituel
        env.tx(day, -1200, "PAIEMENT CB PISCINE")
        env.tx(day, -1200, "PAIEMENT CB PISCINE")
    [a] = alerts(env.get(), "duplicate")
    assert (a["name"], a["amount"], a["count"], a["excess"], a["level"]) == ("TECHNO SHOP", "89.90", 2, "89.90", "warn")
    assert (a["from"], a["to"], a["date"]) == ("2025-06-09", "2025-06-11", "2025-06-11")
    assert (a["transaction"]["id"], a["transaction"]["label"]) == (second, "PAIEMENT CB TECHNO SHOP")


def test_triple_charge_is_one_alert(env):
    for day in ("2025-06-09", "2025-06-09", "2025-06-10"):
        env.tx(day, -2500, "PAIEMENT CB PARKING")
    [a] = alerts(env.get(), "duplicate")
    assert (a["count"], a["excess"]) == (3, "50.00")


def test_refunded_duplicate_is_not_an_alert(env):
    for label in ("TECHNO SHOP", "LIBRAIRIE", "PARKING"):
        env.tx("2025-06-09", -8990, f"PAIEMENT CB {label}")
        env.tx("2025-06-09", -8990, f"PAIEMENT CB {label}")
    env.tx("2025-06-14", 8990, "AVOIR CB TECHNO SHOP", "Shopping")
    env.tx("2025-06-01", 8990, "AVOIR CB LIBRAIRIE", "Shopping")              # rendu avant : sans rapport
    env.tx("2025-06-14", 8000, "AVOIR CB PARKING", "Transport")               # autre montant
    assert {a["name"] for a in alerts(env.get(), "duplicate")} == {"LIBRAIRIE", "PARKING"}


def test_unusual_amount(env):
    for i, cents in enumerate((2000, 2500, 1800, 2200, 3000)):
        env.tx(date(2025, 1, 3) + timedelta(days=17 * i), -cents, "PAIEMENT CB PIZZERIA")
        env.tx(date(2025, 1, 4) + timedelta(days=17 * i), -900, "PAIEMENT CB BOULANGERIE")
        if i:
            env.tx(date(2025, 1, 5) + timedelta(days=17 * i), -2000, "PAIEMENT CB QUATRE ACHATS")
    big = env.tx("2025-06-02", -15000, "PAIEMENT CB PIZZERIA")
    env.tx("2025-06-02", -4900, "PAIEMENT CB BOULANGERIE")                    # cinq fois la médiane mais sous 50 €
    env.tx("2025-06-02", -15000, "PAIEMENT CB QUATRE ACHATS")                 # pas assez d'historique
    env.tx("2025-06-05", -6500, "PAIEMENT CB PIZZERIA")                       # 2,8 fois la médiane
    [a] = alerts(env.get(), "unusual")
    assert (a["name"], a["amount"], a["usual_amount"], a["transaction"]["id"]) == ("PIZZERIA", "150.00", "22.00", big)


def test_new_subscription(env):
    env.monthly("PRLV SEPA NOUVEAU", 5, [-999] * 3)
    env.seen()
    [a] = alerts(env.get(), "new")
    assert (a["name"], a["amount"], a["yearly"], a["cadence"], a["date"], a["level"]) == \
        ("NOUVEAU", "9.99", "119.88", "monthly", "2025-04-05", "info")


def test_nothing_is_new_when_the_history_has_just_started(env):
    env.monthly("PRLV SEPA DEJA LA", 5, [-999] * 3)
    env.tx("2025-04-01", -500, "PAIEMENT CB PREMIER ACHAT")
    assert alerts(env.get(), "new") == []


def test_alert_ids_are_unique_and_stable(env):
    env.monthly("PRLV SEPA STREAMFLIX", 18, [-1349] * 6 + [-1599] * 2, last=(2025, 5))
    env.monthly("PRLV SEPA NOUVEAU", 5, [-999] * 3)
    env.monthly("PRLV SEPA EN RETARD", 5, [-1000] * 6, last=(2025, 5))
    for label in ("PAIEMENT CB TECHNO", "PAIEMENT CB PARKING"):
        env.tx("2025-06-09", -2500, label)
        env.tx("2025-06-09", -2500, label)
    env.seen()
    first = env.get()["alerts"]
    ids = [a["id"] for a in first]
    assert len(set(ids)) == len(ids) == 5 and {a["type"] for a in first} == {
        "price_increase", "new", "missing", "duplicate"}
    assert not any(word in i.upper() for i in ids for word in ("TECHNO", "STREAMFLIX"))    # rien de lisible à garder
    env.at(TODAY + timedelta(days=2))
    env.tx("2025-06-21", -100, "PAIEMENT CB AUTRE")
    assert {a["id"] for a in env.get()["alerts"]} == set(ids)
    levels = [a["level"] for a in first]
    assert levels == sorted(levels, key=["warn", "info"].index)


# --- Abonnement ou charge ---------------------------------------------------------------------------

@pytest.mark.parametrize("category, parent, expected", [
    ("Logement", None, True),
    ("Énergie", "Factures & abonnements", True),
    ("Impôts & taxes", None, True),
    ("Frais bancaires", None, True),
    ("Assurances", "Divers", True),
    ("assurance auto", "Transport", True),
    ("Prêt immobilier", None, True),
    ("Prêt-à-porter", "Shopping", False),
    ("Copropriété", "Logement", True),                      # sous-catégorie d'une racine de charges
    ("Streaming", "Factures & abonnements", False),
    ("Téléphonie/Internet", "Factures & abonnements", False),
    ("Loisirs", None, False),
    (None, None, False),                                    # à classer
])
def test_is_fixed_charge(category, parent, expected):
    assert subs.is_fixed_charge(category, parent) is expected


def test_charges_are_listed_apart(env):
    env.monthly("PRLV SEPA AGENCE LOYER", 5, [-68000] * 6, "Logement")
    env.monthly("PRLV SEPA STREAMFLIX", 8, [-1349] * 6, "Factures & abonnements/Streaming")
    env.monthly("PRLV SEPA CHERE SALLE", 9, [-2990] * 6)
    data = env.get()
    assert [s["name"] for s in data["charges"]] == ["AGENCE LOYER"]
    assert [s["name"] for s in data["subscriptions"]] == ["CHERE SALLE", "STREAMFLIX"]      # par coût annuel
    assert data["totals"]["charges"] == {"active": 1, "late": 0, "monthly": "680.00", "yearly": "8160.00"}
    assert data["totals"]["subscriptions"]["monthly"] == "43.39"


def test_search_text_is_found_in_the_real_label(env):
    """Le lien vers Transactions cherche dans le libellé d'origine, pas dans sa forme normalisée."""
    for i, day in enumerate(("2025-04-05", "2025-05-05", "2025-06-05")):
        env.n += 1
        env.conn.execute("INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents) "
                         "VALUES (1, ?, ?, ?, 'PRLV SEPA ZEDTEL REF CLIENT PRO', -1999)",
                         (f"s{i}", day, f"Prlv Sepa Zedtel ref 2025000{i}X Client Pro"))
    s = every(env.get())["PRLV SEPA ZEDTEL REF CLIENT PRO"]
    assert s["search"] == "ZEDTEL REF"


def test_search_text_fits_the_transactions_tab(env):
    label = "PRLV SEPA " + "ORGANISME AU NOM INTERMINABLE " * 12
    env.monthly(label.strip(), 5, [-1000] * 4)
    [s] = env.get()["subscriptions"]
    assert len(s["search"]) <= 100 and s["search"] in label                    # au-delà de 200, l'onglet refuse


# --- Base de démonstration et volume ------------------------------------------------------------------

@pytest.fixture
def demo():
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import demo as module
    yield module
    sys.path.pop(0)


@pytest.mark.parametrize("seed, today", [(7, date(2026, 12, 23)), (1, date(2026, 3, 9)), (2, date(2026, 5, 31)),
                                         (3, date(2026, 10, 1))])
def test_demo_database(demo, tmp_path, monkeypatch, seed, today):
    """Tous les prélèvements mensuels de la démonstration, et aucun achat par carte."""
    monkeypatch.setattr(tab, "_today", lambda: today)
    demo.build(tmp_path / "demo", today=today, seed=seed)
    client = TestClient(create_app(Settings(data_dir=tmp_path / "demo", password_hash=hash_password(PASSWORD)),
                                   ["abonnements"]))
    client.post("/api/login", json={"password": PASSWORD}, headers=H)
    data = client.get("/api/tabs/abonnements/summary").json()
    monthly = {s["label"] for s in data["subscriptions"] + data["charges"] if s["cadence"] == "monthly"}
    assert monthly == {label for label, *_ in demo.MONTHLY}
    assert not [s["label"] for s in data["subscriptions"] + data["charges"] if "PAIEMENT CB" in s["label"]]
    assert {s["name"] for s in data["subscriptions"]} == {
        "ZEDFIBRE INTERNET", "ZEDMOBILE FORFAIT", "STREAMFLIX", "MUSICALI", "FORMA SALLE DE SPORT"}
    assert all(s["status"] == "active" for s in data["subscriptions"] + data["charges"])
    assert [a["name"] for a in alerts(data, "price_increase")] == ["STREAMFLIX"]
    assert "TECHNO SHOP" in {a["name"] for a in alerts(data, "duplicate")}
    assert [i["name"] for i in data["upcoming"]["income"]["items"]] == ["SOCIETE ORION SALAIRE"]


@pytest.mark.parametrize("merchants", [400, 1])
def test_speed_with_ten_years_of_operations(env, merchants):
    rng = random.Random(3)
    start = TODAY - timedelta(days=3652)
    env.conn.executemany(
        "INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents) VALUES (1,?,?,?,?,?)",
        [(f"v{i}", str(start + timedelta(days=rng.randrange(3653))), label, label, -rng.randint(100, 20000))
         for i in range(30_000) for label in [f"PAIEMENT CB COMMERCE {rng.randrange(merchants)}"]])
    env.conn.commit()
    best = min(_timed(lambda: subs.summary(env.conn, None, TODAY)) for _ in range(3))
    assert best < 0.5                       # large : moins de 50 ms attendues sur un PC, la CI peut être lente


def _timed(fn):
    start = time.perf_counter()
    fn()
    return time.perf_counter() - start
