"""Onglet Analyses : flux, rythme du mois, calendrier, jours de la semaine, répartition et taux d'épargne
(données fictives, insérées en SQL)."""
import time
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.analytics import flows
from app.analytics.periods import Period
from app.analytics.totals import category_rank, totals
from app.auth import hash_password
from app.config import Settings
from app.main import create_app
from app.store.db import connect
from app.tabs import analyses as analyses_tab

PASSWORD = "mot-de-passe-test"
H = {"X-Extranalyzer": "1"}
TODAY = date(2025, 4, 15)
MARCH = {"start": "2025-03-01", "end": "2025-03-31"}
APRIL = {"start": "2025-04-01", "end": "2025-04-30"}
EVER = {"start": "1980-01-01", "end": "2029-12-31"}         # 50 ans : la plus longue période acceptée


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Base vide (un compte courant 1, un livret 2) ; `tx(jour, centimes, catégorie, libellé)` ajoute une opération.
    Aujourd'hui : mardi 15/04/2025."""
    monkeypatch.setattr(analyses_tab, "_today", lambda: TODAY)
    settings = Settings(data_dir=tmp_path / "data", password_hash=hash_password(PASSWORD), max_upload_mb=1)
    client = TestClient(create_app(settings, ["analyses"]))
    assert client.post("/api/login", json={"password": PASSWORD}, headers=H).status_code == 200
    conn = connect(settings.data_dir / "extranalyzer.db")
    cat = {(f"{parent}/{name}" if parent else name): cid for cid, name, parent in conn.execute(
        "SELECT c.id, c.name, p.name FROM categories c LEFT JOIN categories p ON p.id = c.parent_id")}
    conn.executescript("""
        INSERT INTO accounts(id, number, label, kind) VALUES (1, 'A1', 'Courant fictif', 'checking'),
                                                             (2, 'A2', 'Livret fictif', 'savings');
    """)
    count = 0

    def tx(day, cents, category=None, label="CB FICTIF", account=1, mirror=None):
        nonlocal count
        count += 1
        cursor = conn.execute(
            "INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents, category_id, "
            "mirror_of) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (account, f"k{count}", day, label, label.lower(), cents, cat[category] if category else None, mirror))
        conn.commit()
        return cursor.lastrowid

    def synced(day=TODAY, account=1):
        """Synchro réussie ce jour-là : le compte est connu jusque-là, même sans opération récente."""
        link = conn.execute(
            "INSERT INTO bank_links(provider, session_id, aspsp_name, aspsp_country, valid_until, status, created_at) "
            "VALUES ('enablebanking', 's1', 'Banque', 'FR', '2099-01-01', 'active', '2025-01-01')").lastrowid
        conn.execute("INSERT INTO external_accounts(link_id, uid, account_id, ignored, last_sync_at) "
                     "VALUES (?, 'u1', ?, 0, ?)", (link, account, f"{day}T06:00:00+00:00"))
        conn.commit()

    def get(**params):
        r = client.get("/api/tabs/analyses/summary", params=params)
        assert r.status_code == 200, r.text
        return r.json()

    yield SimpleNamespace(client=client, conn=conn, cat=cat, tx=tx, synced=synced, get=get)
    conn.close()


def amounts(items):
    return {i["name"]: i["amount"] for i in items}


def balanced(flow):
    """Somme de gauche = somme de droite = total, au centime ; jamais de ruban négatif ou nul."""
    left, right = (sum(Decimal(i["amount"]) for i in flow[side]) for side in ("sources", "targets"))
    assert left == right == Decimal(flow["total"])
    assert all(Decimal(i["amount"]) > 0 for i in flow["sources"] + flow["targets"])
    return True


# --- Contrat ------------------------------------------------------------------------------------

def test_tab_declaration():
    tab = analyses_tab.TAB
    assert (tab.id, tab.title, tab.order, tab.group) == ("analyses", "Analyses", 12, "suivi")


def test_client_module_follows_the_contract(env):
    js = env.client.get("/static/tabs/analyses.js").text
    assert 'export const id = "analyses"' in js and 'export const title = "Analyses"' in js
    assert "export async function render(" in js
    assert "innerHTML" not in js and "cssText" not in js


@pytest.mark.parametrize("params", [
    {"start": "2025-02-01", "end": "2025-01-01"}, {"start": "2025-13-01", "end": "2025-12-31"},
    {"end": "2025-01-31"}, {**MARCH, "accounts": "1,x"}, {**MARCH, "cstart": "2025-01-01"}])
def test_invalid_scope_is_rejected(env, params):
    assert env.client.get("/api/tabs/analyses/summary", params=params).status_code == 422


@pytest.mark.parametrize("params", [MARCH, APRIL, EVER, {"start": "2025-01-01", "end": "2025-12-31"},
                                    {"start": "2090-01-01", "end": "2090-12-31"}])
def test_empty_database(env, params):
    s = env.get(**params)
    assert s["flow"] == {"sources": [], "targets": [], "total": "0.00"}
    assert s["rhythm"] is None and s["calendar"] is None and s["weekdays"] is None
    assert s["breakdown"] == [] and s["savings_rate"]["months"] == []
    assert s["savings_rate"]["average_rate"] is None


def test_no_account_selected_gives_nothing(env):
    """[] = aucun compte : résultat vide, sans erreur (l'API n'y mène pas, l'analyse doit le supporter)."""
    env.tx("2025-03-05", -5000, "Courses")
    s = flows.summary(env.conn, Period(date(2025, 3, 1), date(2025, 3, 31)), [], TODAY)
    assert s["flow"] == {"sources": [], "targets": [], "total": 0}
    assert s["rhythm"] is None and s["calendar"] is None and s["weekdays"] is None and s["breakdown"] == []


def test_accounts_scope(env):
    env.tx("2025-03-05", -5000, "Courses")
    env.tx("2025-03-06", -700, "Courses", account=2)
    assert amounts(env.get(**MARCH)["flow"]["targets"]) == {"Courses": "50.00"}      # comptes courants par défaut
    assert amounts(env.get(**MARCH, accounts="2")["flow"]["targets"]) == {"Courses": "7.00"}
    assert env.get(**MARCH, accounts="999")["rhythm"] is None


def test_periods_without_bounds(env):
    env.tx("2024-12-20", -4000, "Courses")
    env.tx("2025-03-05", -5000, "Courses")
    started = time.perf_counter()
    s = env.get(**EVER)
    assert time.perf_counter() - started < 1
    assert balanced(s["flow"]) and s["flow"]["total"] == "90.00"
    assert s["calendar"]["mode"] == "year"
    assert len(s["calendar"]["amounts"]) <= 366
    assert [m["month"] for m in s["savings_rate"]["months"]] == ["2024-12", "2025-01", "2025-02", "2025-03"]
    for extreme in ({"start": "0001-01-01", "end": "0001-01-31"}, {"start": "9999-12-01", "end": "9999-12-31"}):
        assert env.client.get("/api/tabs/analyses/summary", params=extreme).status_code == 422


def test_analysis_supports_any_date(env):
    """Le calcul lui-même tient de l'an 1 à l'an 9999, quelles que soient les bornes de l'API."""
    env.tx("2024-12-20", -4000, "Courses")
    env.tx("2025-03-05", -5000, "Courses")
    s = flows.summary(env.conn, Period(date.min, date.max), None, TODAY)
    assert s["flow"]["total"] == 9000 and len(s["calendar"]["amounts"]) <= 366
    for p in (Period(date.min, date.min), Period(date.max, date.max), Period(date.min, date(1, 1, 31))):
        assert flows.summary(env.conn, p, None, TODAY)["calendar"] is None


# --- Flux ----------------------------------------------------------------------------------------

def test_flow_balances_with_a_remainder(env):
    env.tx("2025-03-03", 200000, "Revenus/Salaire")
    env.tx("2025-03-04", 3000, "Revenus/Remboursements de proches")
    env.tx("2025-03-05", 1000)                                       # crédit à classer
    env.tx("2025-03-06", -60000, "Logement")
    env.tx("2025-03-07", -4000, "Transport/Train")
    env.tx("2025-03-08", -1000, "Transport")
    env.tx("2025-03-09", -2500)                                      # débit à classer
    env.tx("2025-03-10", -30000, "Épargne/Livret Bleu")
    flow = env.get(**MARCH)["flow"]
    assert balanced(flow) and flow["total"] == "2040.00"
    assert [(i["name"], i["amount"], i["role"], i["kind"]) for i in flow["sources"]] == [
        ("Salaire", "2000.00", "income", "income"),
        ("Remboursements de proches", "30.00", "income", "income"),
        ("Crédits à classer", "10.00", "unclassified", "income")]
    assert [(i["name"], i["amount"], i["role"], i["kind"]) for i in flow["targets"]] == [
        ("Logement", "600.00", "category", "expense"),
        ("Transport", "50.00", "category", "expense"),
        ("À classer", "25.00", "unclassified", "expense"),
        ("Épargne", "300.00", "savings", "savings"),
        ("Reste", "1065.00", "balance", "balance")]
    assert flow["targets"][0]["id"] == env.cat["Logement"] and flow["targets"][2]["id"] is None
    assert flow["sources"][0]["id"] == env.cat["Revenus/Salaire"]


def test_flow_draws_on_the_balance_when_spending_exceeds_income(env):
    env.tx("2025-03-03", 10000, "Revenus/Salaire")
    env.tx("2025-03-06", -25000, "Logement")
    env.tx("2025-03-10", -5000, "Épargne/Livret Bleu")
    flow = env.get(**MARCH)["flow"]
    assert balanced(flow) and flow["total"] == "300.00"
    assert flow["sources"][-1]["name"] == "Puisé dans le solde" and flow["sources"][-1]["amount"] == "200.00"
    assert flow["sources"][-1]["kind"] == "balance"
    assert "Reste" not in amounts(flow["targets"])


def test_flow_without_any_income(env):
    env.tx("2025-03-06", -25000, "Logement")
    flow = env.get(**MARCH)["flow"]
    assert balanced(flow)
    assert amounts(flow["sources"]) == {"Puisé dans le solde": "250.00"}


def test_flow_negative_items_change_side(env):
    env.tx("2025-03-03", 100000, "Revenus/Salaire")
    env.tx("2025-03-04", -2000, "Revenus/Remboursements de proches")  # rendu à un proche : sort
    env.tx("2025-03-05", 9000, "Santé")                               # remboursé plus que dépensé
    env.tx("2025-03-06", -4000, "Santé")
    env.tx("2025-03-10", 30000, "Épargne/Livret Bleu")                # retrait net du livret
    env.tx("2025-03-11", -70000, "Logement")
    flow = env.get(**MARCH)["flow"]
    assert balanced(flow) and flow["total"] == "1350.00"
    assert [(i["name"], i["amount"], i["role"], i["kind"]) for i in flow["sources"]] == [
        ("Salaire", "1000.00", "income", "income"),
        ("Santé", "50.00", "refund", "expense"),
        ("Retraits d'épargne", "300.00", "savings", "savings")]
    assert [(i["name"], i["amount"], i["role"], i["kind"]) for i in flow["targets"]] == [
        ("Logement", "700.00", "category", "expense"),
        ("Remboursements de proches", "20.00", "payback", "income"),
        ("Reste", "630.00", "balance", "balance")]


ROOTS = ["Courses", "Restauration", "Transport", "Logement", "Factures & abonnements", "Santé", "Loisirs", "Shopping",
         "Cadeaux", "Divers"]


def test_flow_groups_small_categories(env):
    for i, name in enumerate(ROOTS):
        env.tx("2025-03-05", -(i + 1) * 1000, name)
    flow = env.get(**MARCH)["flow"]
    assert balanced(flow) and flow["total"] == "550.00"
    named = [i for i in flow["targets"] if i["role"] == "category"]
    assert [i["name"] for i in named] == ROOTS[:2:-1]                 # les 7 plus grosses
    others = flow["targets"][-1]
    assert (others["name"], others["role"], others["amount"], others["id"], others["slot"]) == \
        ("Autres", "others", "60.00", None, None)
    assert others["members"] == ["Transport", "Restauration", "Courses"]
    assert len({i["slot"] for i in named}) == 7 and all(1 <= i["slot"] <= 8 for i in named)


def test_flow_does_not_hide_a_single_category_behind_others(env):
    for i, name in enumerate(ROOTS[:8]):
        env.tx("2025-03-05", -(i + 1) * 1000, name)
    targets = env.get(**MARCH)["flow"]["targets"]
    assert [i["name"] for i in targets] == ROOTS[7::-1]
    assert [i["slot"] for i in targets][-1] is None                  # huitième : couleur neutre


def test_the_rest_is_not_confused_with_a_category_named_others(env):
    env.conn.execute("UPDATE categories SET name = 'Autres' WHERE id = ?", (env.cat["Divers"],))
    for i, name in enumerate(ROOTS):
        env.tx("2025-03-05", -(i + 1) * 1000, name)
    targets = env.get(**MARCH)["flow"]["targets"]
    assert (targets[0]["name"], targets[0]["role"], targets[0]["id"]) == ("Autres", "category", env.cat["Divers"])
    assert (targets[-1]["name"], targets[-1]["role"]) == ("Autres catégories", "others")


def test_many_income_sources_are_grouped(env):
    parent = env.cat["Revenus"]
    for i in range(12):
        env.cat[f"R{i}"] = env.conn.execute(
            "INSERT INTO categories(name, parent_id, kind) VALUES (?, ?, 'income')", (f"R{i}", parent)).lastrowid
        env.tx("2025-03-05", (i + 1) * 1000, f"R{i}")
    flow = env.get(**MARCH)["flow"]
    assert balanced(flow) and len(flow["sources"]) == 7
    assert flow["sources"][-1]["name"] == "Autres entrées" and flow["sources"][-1]["amount"] == "210.00"


def test_colours_follow_the_category_not_its_rank_in_the_period(env):
    env.tx("2025-02-05", -9000, "Courses")
    env.tx("2025-02-05", -1000, "Logement")
    env.tx("2025-03-05", -1000, "Courses")
    env.tx("2025-03-05", -9000, "Logement")
    slots = [{i["name"]: i["slot"] for i in env.get(**p)["flow"]["targets"]}
             for p in ({"start": "2025-02-01", "end": "2025-02-28"}, MARCH)]
    assert slots[0] == slots[1] and slots[0]["Courses"] != slots[0]["Logement"]


def test_colours_are_those_of_the_overview(env):
    """Même ordre que `category_rank` (Vue d'ensemble), dont les sept premières prennent --chart-2 à --chart-8."""
    for i, name in enumerate(ROOTS):
        env.tx("2025-02-05", -(i + 1) * 1000, name)
        env.tx("2025-03-05", -(len(ROOTS) - i) * 100, name)
    rank = [name for _, name in category_rank(env.conn, Period(date(2025, 2, 1), date(2025, 3, 31)), None)]
    slots = {r["name"]: r["slot"] for r in env.get(**MARCH)["breakdown"]}
    assert [slots[name] for name in rank] == [2, 3, 4, 5, 6, 7, 8, None, None, None]


def test_flow_matches_the_overview_totals(env):
    """Mêmes chiffres que la Vue d'ensemble : virement interne apparié non classé = épargne, jambes miroir ignorées."""
    env.tx("2025-03-03", 150000, "Revenus/Salaire")
    env.tx("2025-03-06", -25012, "Logement")
    source = env.tx("2025-03-10", -5000, None, "VIR INTERNE")
    env.tx("2025-03-10", 5000, None, "VIR INTERNE", account=2, mirror=source)
    env.tx("2025-03-12", -333)
    s = env.get(**MARCH)
    t = totals(env.conn, Period(date(2025, 3, 1), date(2025, 3, 31)), None)
    by_name = {i["name"]: Decimal(i["amount"]) for i in s["flow"]["targets"]}
    assert balanced(s["flow"])
    assert by_name["Épargne"] == t.savings_net == Decimal("50.00")
    assert by_name["Reste"] == t.balance
    assert by_name["Logement"] + by_name["À classer"] == t.expenses


# --- Rythme du mois --------------------------------------------------------------------------------

def _routine(env):
    """Loyer 600 € le 1er, marché 50 € le 5 et le 20 de janvier à mars ; avril : loyer et 80 € le 5."""
    for month in ("01", "02", "03", "04"):
        env.tx(f"2025-{month}-01", -60000, "Logement", "PRLV LOYER FICTIF")
        env.tx(f"2025-{month}-03", 200000, "Revenus/Salaire", "VIR SALAIRE FICTIF")
        if month != "04":
            env.tx(f"2025-{month}-05", -5000, "Courses", "CB MARCHE FICTIF")
            env.tx(f"2025-{month}-20", -5000, "Courses", "CB MARCHE FICTIF")
    env.tx("2025-04-05", -8000, "Courses", "CB MARCHE FICTIF")


def test_rhythm_of_the_month_in_progress(env):
    _routine(env)
    env.synced()
    r = env.get(**APRIL)["rhythm"]
    assert (r["month"], r["as_of"], r["in_progress"], r["previous_month"]) == ("2025-04", "2025-04-15", True, "2025-03")
    assert r["history_months"] == ["2025-01", "2025-02", "2025-03"]
    assert (r["spent"], r["usual"], r["projection"]) == ("680.00", "650.00", "730.00")
    assert len(r["current"]) == 15 and r["current"][0] == "600.00" and r["current"][-1] == "680.00"
    assert len(r["previous"]) == 31 and r["previous"][-1] == "700.00"
    assert len(r["average"]) == 30 and (r["average"][3], r["average"][-1]) == ("600.00", "700.00")
    assert (r["last_operation"], r["stale"]) == ("2025-04-05", False)


def test_late_data_are_not_days_without_spending(env):
    """Synchro arrêtée le 5 : le rythme s'arrête là, et la projection garde le marché du 20."""
    _routine(env)
    s = env.get(**APRIL)
    r = s["rhythm"]
    assert (r["as_of"], r["stale"], r["in_progress"]) == ("2025-04-05", True, True)
    assert (r["spent"], r["usual"], r["projection"]) == ("680.00", "650.00", "730.00")
    assert s["calendar"]["amounts"][4] == "80.00" and s["calendar"]["amounts"][5] is None
    assert sum(d["days"] for d in s["weekdays"]["rows"]) == 5
    assert env.get(**MARCH)["rhythm"]["stale"] is False              # un mois passé n'a pas de retard
    env.synced("2025-04-12")                                         # trois jours : retard normal
    assert (env.get(**APRIL)["rhythm"]["as_of"], env.get(**APRIL)["rhythm"]["stale"]) == ("2025-04-15", False)


def test_rhythm_of_a_finished_month(env):
    _routine(env)
    env.synced()
    r = env.get(**MARCH)["rhythm"]
    assert (r["as_of"], r["in_progress"], r["projection"], r["spent"]) == ("2025-03-31", False, None, "700.00")
    assert len(r["current"]) == 31 and r["history_months"] == ["2025-01", "2025-02"]
    # Période d'un an qui dépasse aujourd'hui : le dernier mois est celui d'aujourd'hui.
    assert env.get(start="2025-01-01", end="2025-12-31")["rhythm"]["as_of"] == "2025-04-15"


def test_rhythm_without_history(env):
    env.tx("2025-04-02", -1000, "Courses")
    r = env.get(**APRIL)["rhythm"]
    assert (r["spent"], r["usual"], r["projection"], r["previous"], r["average"]) == ("10.00", None, None, None, None)
    assert r["history_months"] == []


def test_rhythm_stops_at_the_last_statement(env):
    """Relevés importés jusqu'en février : le rythme montre février, pas un mois d'avril vide."""
    env.tx("2025-01-05", -1000, "Courses")
    env.tx("2025-02-10", -3000, "Courses")
    env.synced("2025-02-28")
    r = env.get(start="2025-01-01", end="2025-12-31")["rhythm"]
    assert (r["month"], r["as_of"], r["in_progress"], r["spent"]) == ("2025-02", "2025-02-28", False, "30.00")


def test_a_past_month_cut_short_is_not_quiet(env):
    """Dernière synchro le 5 mars, vu le 15 avril : la fin de mars est inconnue, pas sans dépense."""
    for month in ("01", "02", "03"):
        env.tx(f"2025-{month}-05", -5000, "Courses")
        if month != "03":
            env.tx(f"2025-{month}-20", -5000, "Courses")
    env.synced("2025-03-05")
    s = env.get(**MARCH)
    r = s["rhythm"]
    assert (r["as_of"], r["stale"], r["in_progress"], r["projection"]) == ("2025-03-05", True, False, None)
    assert (r["spent"], r["usual"]) == ("50.00", "50.00")
    assert s["calendar"]["amounts"][4] == "50.00" and set(s["calendar"]["amounts"][5:]) == {None}


def test_a_custom_period_that_is_over_has_no_projection(env):
    _routine(env)
    env.synced()
    r = env.get(start="2025-04-01", end="2025-04-10")["rhythm"]
    assert (r["as_of"], r["stale"], r["in_progress"], r["projection"]) == ("2025-04-10", False, False, None)


def test_rhythm_average_of_months_of_different_lengths(env):
    """La fin d'un mois court se compare à la fin des mois longs (le total du mois)."""
    env.tx("2025-01-01", 200000, "Revenus/Salaire")
    env.tx("2025-01-31", -10000, "Logement")
    env.tx("2025-02-28", -9000, "Logement")
    r = env.get(start="2025-02-01", end="2025-02-28")["rhythm"]
    assert len(r["average"]) == 28 and (r["average"][26], r["average"][27]) == ("0.00", "100.00")
    assert r["usual"] == "100.00"


def test_rhythm_leaves_out_a_first_month_that_starts_late(env):
    """Données connues depuis le 25 février : ce mois presque vide ne fait pas une habitude."""
    env.tx("2025-02-25", -1000, "Courses")
    env.tx("2025-03-05", -70000, "Logement")
    env.tx("2025-04-05", -70000, "Logement")
    r = env.get(**APRIL)["rhythm"]
    assert (r["history_months"], r["usual"], r["projection"]) == (["2025-03"], "700.00", "700.00")
    r = env.get(**MARCH)["rhythm"]
    assert (r["history_months"], r["usual"], r["previous"], r["average"]) == ([], None, None, None)


def test_rhythm_leaves_out_months_without_any_operation(env):
    """Relevé manquant : un mois inconnu n'est pas un mois à 0 €."""
    for month in ("01", "02", "04"):
        env.tx(f"2025-{month}-05", -70000, "Logement")
    r = env.get(**APRIL)["rhythm"]
    assert (r["history_months"], r["usual"], r["previous"]) == (["2025-01", "2025-02"], "700.00", None)


# --- Calendrier ----------------------------------------------------------------------------------------

def test_calendar_of_one_month(env):
    env.tx("2025-04-02", -1000, "Courses")
    env.tx("2025-04-02", -500)                                       # à classer : une dépense
    env.tx("2025-04-03", 200000, "Revenus/Salaire")                  # ni les revenus ni l'épargne
    env.tx("2025-04-03", -10000, "Épargne/Livret Bleu")
    env.tx("2025-04-04", 700, "Courses")                             # remboursement
    env.synced()
    c = env.get(**APRIL)["calendar"]
    assert (c["mode"], c["start"], c["end"], len(c["amounts"])) == ("month", "2025-04-01", "2025-04-30", 30)
    assert c["amounts"][0] is None                                   # avant la première opération : inconnu
    assert (c["amounts"][1], c["counts"][1], c["levels"][1]) == ("15.00", 2, 5)
    assert (c["amounts"][2], c["counts"][2], c["levels"][2]) == ("0.00", 0, 0)
    assert (c["amounts"][3], c["levels"][3]) == ("-7.00", 0)
    assert c["amounts"][14] == "0.00" and c["amounts"][15] is None   # demain : inconnu, pas zéro
    assert c["levels"][15] == 0


def test_calendar_covers_twelve_months_at_most(env):
    env.tx("2023-01-10", -1000, "Courses")
    env.tx("2025-04-10", -1000, "Courses")
    c = env.get(start="2023-01-01", end="2025-04-30")["calendar"]
    assert (c["mode"], c["start"], c["end"]) == ("year", "2024-05-01", "2025-04-15")
    c = env.get(start="2024-01-01", end="2024-12-31")["calendar"]
    assert (c["start"], c["end"], len(c["amounts"])) == ("2024-01-01", "2024-12-31", 366)


def test_calendar_levels_are_quantiles(env):
    """Un loyer de 1 000 € ne doit pas écraser les autres jours."""
    for day, cents in enumerate([100, 200, 300, 400, 500, 600, 700, 800, 900, 100000], start=1):
        env.tx(f"2025-03-{day:02d}", -cents, "Courses")
    levels = env.get(**MARCH)["calendar"]["levels"]
    assert levels[:11] == [1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 0]


# --- Jours de la semaine -----------------------------------------------------------------------------

def test_weekday_average_uses_elapsed_days(env):
    env.tx("2025-03-01", -10, "Courses", "CB UN")                    # samedi ; ouvre la période
    env.tx("2025-03-08", -5000, "Courses", "CB DEUX")                # samedis
    env.tx("2025-03-15", -4990, "Courses", "CB TROIS")
    env.tx("2025-03-17", -900, "Courses", "CB QUATRE")               # lundi
    env.synced()
    w = env.get(**MARCH)["weekdays"]
    assert [d["days"] for d in w["rows"]] == [5, 4, 4, 4, 4, 5, 5]   # lundi en premier
    assert (w["rows"][5]["amount"], w["rows"][0]["amount"], w["rows"][1]["amount"]) == ("20.00", "1.80", "0.00")
    assert w["top"] == 5 and w["excluded"] == 0


def test_weekdays_ignore_the_future(env):
    env.tx("2025-04-01", -1000, "Courses", "CB UN")
    env.synced()
    w = env.get(**APRIL)["weekdays"]                                 # du mardi 1er au mardi 15 avril
    assert [d["days"] for d in w["rows"]] == [2, 3, 2, 2, 2, 2, 2]
    assert w["rows"][1]["amount"] == "3.33"


def test_weekdays_leave_out_recurring_expenses(env):
    """Le loyer est écarté même sur un seul mois ; les courses, stables mais fréquentes, restent."""
    _routine(env)
    for month in ("01", "02", "03"):
        for day in ("08", "11", "25"):
            env.tx(f"2025-{month}-{day}", -2000, "Courses", "CB MARCHE FICTIF")
    w = env.get(**MARCH)["weekdays"]
    assert w["excluded"] == 1
    # 1er mars (samedi) : loyer seul. Marché : 5 (me), 8 (sa), 11 (ma), 20 (je), 25 (ma).
    assert [d["amount"] for d in w["rows"]] == ["0.00", "10.00", "12.50", "12.50", "0.00", "4.00", "0.00"]


def test_weekdays_recognise_a_recurring_expense_from_its_first_month(env):
    """Janvier ouvre les données : le loyer s'y reconnaît grâce aux mois suivants."""
    _routine(env)
    w = env.get(start="2025-01-01", end="2025-01-31")["weekdays"]
    assert w["excluded"] == 2                                        # loyer, et marché deux fois par mois
    assert all(d["amount"] == "0.00" for d in w["rows"])


def test_weekdays_leave_out_a_subscription_whose_price_changed(env):
    """Neuf mois à 10 €, puis trois à 15 € : l'abonnement reste une échéance pendant ses mois à 10 €."""
    for month in range(4, 13):
        env.tx(f"2024-{month:02d}-10", -1000, "Loisirs", "PRLV ABONNEMENT FICTIF")
    for month in ("01", "02", "03"):
        env.tx(f"2025-{month}-10", -1500, "Loisirs", "PRLV ABONNEMENT FICTIF")
    w = env.get(start="2024-06-01", end="2024-06-30")["weekdays"]
    assert (w["excluded"], w["top"]) == (1, None)


def test_weekdays_keep_an_irregular_merchant(env):
    """Trois mois semblables par hasard ne font pas d'un commerce une échéance."""
    for month, cents in enumerate([1000, 3000, 7000, 2000, 5000, 5100, 5200, 900, 4000, 1500], start=1):
        env.tx(f"2024-{month:02d}-10", -cents, "Restauration", "CB RESTAURANT FICTIF")
    w = env.get(start="2024-06-01", end="2024-06-30")["weekdays"]
    assert (w["excluded"], w["rows"][0]["amount"]) == (0, "12.75")    # 51 € un lundi sur quatre


def test_weekdays_count_only_the_recurring_expenses_of_the_period(env):
    _routine(env)
    w = env.get(start="2025-04-02", end="2025-04-15")["weekdays"]
    assert w["excluded"] == 1                                        # le marché du 5, pas le loyer du 1er


def test_weekdays_cover_the_two_latest_years(env):
    env.tx("2015-01-10", -99900, "Courses", "CB ANCIEN")
    env.tx("2025-04-10", -1000, "Courses", "CB RECENT")
    w = env.get(**EVER)["weekdays"]
    assert (w["start"], w["end"]) == ("2023-05-01", "2025-04-15")
    assert w["top"] == 3                                             # le jeudi 10/04/2025, pas le samedi de 2015


def test_weekdays_without_variable_spending(env):
    env.tx("2025-03-03", 200000, "Revenus/Salaire")
    w = env.get(**MARCH)["weekdays"]
    assert w["top"] is None and all(d["amount"] == "0.00" for d in w["rows"])


# --- Répartition détaillée -----------------------------------------------------------------------------

def test_breakdown_lists_roots_and_children(env):
    env.tx("2025-03-05", -6000, "Transport/Carburant")
    env.tx("2025-03-06", -4000, "Transport/Train")
    env.tx("2025-03-07", -1000, "Transport")
    env.tx("2025-03-08", -3000, "Courses")
    env.tx("2025-03-08", -500)
    env.tx("2025-03-09", 2000, "Santé")
    rows = env.get(**MARCH)["breakdown"]
    assert [(r["name"], r["amount"]) for r in rows] == [
        ("Transport", "110.00"), ("Courses", "30.00"), ("À classer", "5.00"), ("Santé", "-20.00")]
    assert [(c["name"], c["amount"]) for c in rows[0]["children"]] == [
        ("Carburant", "60.00"), ("Train", "40.00"), ("Sans sous-catégorie", "10.00")]
    assert rows[0]["children"][0]["id"] == env.cat["Transport/Carburant"]
    assert rows[1]["children"] == [] and rows[2]["id"] is None
    slots = {i["name"]: i["slot"] for i in env.get(**MARCH)["flow"]["targets"]}
    assert rows[0]["slot"] == slots["Transport"]                     # même couleur que dans le flux


# --- Taux d'épargne ------------------------------------------------------------------------------------

def test_savings_rate_by_month(env):
    env.tx("2025-01-03", 200000, "Revenus/Salaire")
    env.tx("2025-01-10", -50000, "Épargne/Livret Bleu")
    env.tx("2025-02-10", -10000, "Épargne/Livret Bleu")              # pas de revenu : pas de taux
    env.tx("2025-03-03", 200000, "Revenus/Salaire")
    env.tx("2025-03-10", 20000, "Épargne/Livret Bleu")               # retrait : taux négatif
    r = env.get(start="2025-01-01", end="2025-04-30")["savings_rate"]
    assert [(m["month"], m["rate"]) for m in r["months"]] == [
        ("2025-01", 0.25), ("2025-02", None), ("2025-03", -0.1)]
    assert (r["income"], r["savings"], r["average_rate"], r["target"]) == ("4000.00", "400.00", 0.1, 0.2)


def test_savings_rate_without_income(env):
    env.tx("2025-03-10", -10000, "Épargne/Livret Bleu")
    r = env.get(**MARCH)["savings_rate"]
    assert r["average_rate"] is None and r["months"][0]["rate"] is None


def test_old_months_keep_exact_totals(env):
    """Au-delà de deux ans, la lecture est agrégée par mois : mêmes totaux que la Vue d'ensemble, au centime."""
    first = date(2020, 1, 15)
    names = ["Courses", "Transport/Train", "Revenus/Salaire", "Épargne/Livret Bleu", None]
    for i in range(400):
        sign = 1 if names[i % 5] == "Revenus/Salaire" or i % 17 == 0 else -1
        env.tx((first + timedelta(days=i * 5)).isoformat(), sign * (1000 + 37 * i), names[i % 5])
    p = Period(date(2020, 2, 10), date(2025, 6, 30))                 # commence au milieu d'un mois
    s, t = env.get(start=p.start.isoformat(), end=p.end.isoformat()), totals(env.conn, p, None)
    assert balanced(s["flow"])
    assert sum(Decimal(r["amount"]) for r in s["breakdown"]) == t.expenses
    assert (Decimal(s["savings_rate"]["income"]), Decimal(s["savings_rate"]["savings"])) == (t.income, t.savings_net)
    months = {m["month"]: m for m in s["savings_rate"]["months"]}
    assert len(months) == flows.RATE_MONTHS
    march = totals(env.conn, Period(date(2021, 3, 1), date(2021, 3, 31)), None)
    assert (Decimal(months["2021-03"]["income"]), Decimal(months["2021-03"]["savings"])) == \
        (march.income, march.savings_net)


def test_savings_rate_is_bounded_to_the_latest_months(env):
    env.tx("1990-01-01", 100, "Revenus/Salaire")
    env.tx("2025-04-01", 100, "Revenus/Salaire")
    months = env.get(**EVER)["savings_rate"]["months"]
    assert len(months) == flows.RATE_MONTHS and months[-1]["month"] == "2025-04"


# --- Charge -------------------------------------------------------------------------------------------------

def test_thirty_thousand_operations_stay_fast(env):
    """10 ans et 30 000 opérations : la route agrège en SQL (borne large, l'intégration continue est lente)."""
    ids = [env.cat[n] for n in ROOTS] + [env.cat["Transport/Train"], env.cat["Revenus/Salaire"], None]
    first = date(2015, 5, 1)
    env.conn.executemany(
        "INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents, category_id) "
        "VALUES (1, ?, ?, ?, ?, ?, ?)",
        ((f"b{i}", (first + timedelta(days=i % 3600)).isoformat(), f"L{i % 400}", f"l{i % 400}",
          (1 if i % 13 == 11 else -1) * (100 + i % 5000), ids[i % 13]) for i in range(30000)))
    env.conn.commit()
    env.get(**EVER)
    started = time.perf_counter()
    s = env.get(**EVER)
    assert time.perf_counter() - started < 1
    assert balanced(s["flow"])
