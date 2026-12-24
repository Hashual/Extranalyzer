"""Onglet « Fiscalité » : ce que l'appli tire des données, tri des fiches et API (données fictives, dates fixes)."""
import sys
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.auth import hash_password
from app.config import Settings
from app.fiscal import summary as fiscal
from app.fiscal.rules import latest
from app.main import create_app
from app.store.db import connect

PASSWORD = "mot-de-passe-test"
H = {"X-Extranalyzer": "1"}
TODAY = date(2026, 12, 25)
URL = "/api/tabs/fiscalite"


class Env:
    def __init__(self, client, conn):
        self.client, self.conn, self.n = client, conn, 0
        self.cat = {(f"{p}/{n}" if p else n): i for i, n, p in conn.execute(
            "SELECT c.id, c.name, p.name FROM categories c LEFT JOIN categories p ON p.id = c.parent_id")}
        conn.execute("INSERT INTO accounts(id, number, label, kind) VALUES (1, 'A1', 'Courant fictif', 'checking')")

    def account(self, label, kind="savings"):
        self.n += 1
        return self.conn.execute("INSERT INTO accounts(number, label, kind) VALUES (?, ?, ?)",
                                 (f"N{self.n}", label, kind)).lastrowid

    def wallet(self, provider, label=None, address=None, category=None):
        self.n += 1
        return self.conn.execute(
            "INSERT INTO wallets(address, label, created_at, provider, savings_category_id) VALUES (?, ?, ?, ?, ?)",
            (address or f"w{self.n}", label or provider.title(), "2026-01-05T08:00:00+00:00", provider,
             self.cat[category] if category else None)).lastrowid

    def reading(self, wallet, day, *positions):
        snapshot = self.conn.execute("INSERT INTO wallet_snapshots(wallet_id, taken_at, status, total_eur_cents) "
                                     "VALUES (?, ?, 'ok', 0)", (wallet, f"{day}T08:00:00+00:00")).lastrowid
        for kind, symbol in positions:
            self.conn.execute("INSERT INTO wallet_positions(snapshot_id, kind, symbol, amount) VALUES (?, ?, ?, '1')",
                              (snapshot, kind, symbol))

    def tx(self, day, cents, label="LIBELLE FICTIF", category=None, account=1, mirror=None):
        self.n += 1
        return self.conn.execute(
            "INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents, category_id, "
            "mirror_of, manual) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (account, f"k{self.n}", day, label, label, cents, self.cat[category] if category else None, mirror,
             int(category is not None))).lastrowid

    def summary(self):
        self.conn.commit()
        r = self.client.get(f"{URL}/summary")
        assert r.status_code == 200, r.text
        return r.json()

    def topic(self, topic_id):
        return next((t for t in self.summary()["topics"] if t["id"] == topic_id), None)

    def mark(self, topic_id, answer=None, status=None):
        self.conn.commit()
        return self.client.put(f"{URL}/topics/{topic_id}", json={"answer": answer, "status": status}, headers=H)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr("app.tabs.fiscalite._today", lambda: TODAY)
    settings = Settings(data_dir=tmp_path / "data", password_hash=hash_password(PASSWORD), max_upload_mb=1)
    client = TestClient(create_app(settings))
    assert client.post("/api/login", json={"password": PASSWORD}, headers=H).status_code == 200
    conn = connect(settings.data_dir / "extranalyzer.db")
    yield Env(client, conn)
    conn.close()


def ids(summary):
    return {t["id"] for t in summary["topics"]}


# --- Fiches affichées selon les comptes ---------------------------------------------------------------------------

def test_empty_database_only_shows_what_may_concern_everyone(env):
    s = env.summary()
    assert (s["income_year"], s["declared_in"], s["freshness"]) == (2026, 2027, "ok")
    assert ids(s) == {"autres-comptes-etranger", "dons", "garde-enfants", "emploi-domicile", "cotisation-syndicale"}
    assert s["progress"] == {"done": 0, "total": 1}            # aucune dépense repérée : elles n'attendent rien
    assert all(t["verified_on"] and t["sources"] for t in s["topics"])


def test_kraken_account_is_to_declare_with_its_form_and_box(env):
    wallet = env.wallet("kraken", "Kraken")
    env.reading(wallet, "2026-11-21", ("token", "BTC"))
    env.reading(wallet, "2026-12-20", ("token", "BTC"))
    t = env.topic("compte-kraken")
    assert t["group"] == "declare" and "3916" in t["form"]
    assert [b["code"] for b in t["boxes"]] == ["8UU"]
    assert "21/11/2026" in t["facts"][0]["text"] and "Kraken" in t["facts"][0]["text"]
    assert {"ventes-cryptos", "staking"} <= ids(env.summary())


def test_trade_republic_pea_and_solana_topics_follow_the_accounts(env):
    env.wallet("traderepublic", "Trade Republic CTO", "traderepublic:cto")
    s = ids(env.summary())
    assert {"compte-trade-republic", "revenus-trade-republic", "cryptos-trade-republic"} <= s
    assert not {"pea", "compte-kraken", "ventes-cryptos", "portefeuille-solana"} & s
    env.wallet("traderepublic", "Mon plan", "traderepublic:pea")
    env.wallet("solana", "Portefeuille fictif")
    s = ids(env.summary())
    assert {"pea", "ventes-cryptos", "staking", "portefeuille-solana"} <= s and "compte-kraken" not in s


@pytest.mark.parametrize("label, topic", [
    ("LIVRET A", "livrets-exoneres"), ("Livret Bleu", "livrets-exoneres"), ("LIVRET JEUNE", "livrets-exoneres"),
    ("LDDS M FICTIF", "livrets-exoneres"), ("Livret Développement Durable et Solidaire", "livrets-exoneres"),
    ("Livret d'Épargne Populaire", "livrets-exoneres"), ("CEL", "cel"), ("Compte Épargne-Logement", "cel"),
    ("LIVRET FIDELITE", "autre-epargne"), ("PEL", "autre-epargne"), ("LIVRET ACTION", "autre-epargne")])
def test_savings_accounts_are_sorted_by_name(env, label, topic):
    env.account(label)
    found = ids(env.summary()) & {"livrets-exoneres", "cel", "autre-epargne"}
    assert found == {topic}
    assert env.topic(topic)["facts"][0]["text"].startswith(f"« {label} »")


def test_interest_of_the_year_is_shown_per_account(env):
    livret = env.account("LIVRET BLEU")
    env.tx("2026-12-31", 18450, "INTERETS CREDITEURS", "Épargne/Intérêts", livret)
    env.tx("2025-12-31", 9900, "INTERETS CREDITEURS", "Épargne/Intérêts", livret)          # autre année
    env.tx("2026-05-02", 20000, "VIR DE C/C", "Épargne/Livret Bleu", livret)
    env.account("LIVRET JEUNE")
    t = env.topic("livrets-exoneres")
    assert t["group"] == "nothing"
    assert [(f["amount"], f["kind"]) for f in t["facts"]] == [("184.50", "savings"), (None, None)]


# --- Cryptos : versements et retours, jamais de plus-value ----------------------------------------------------------

def test_money_coming_back_from_kraken_is_pointed_out(env):
    env.wallet("kraken", "Kraken", category="Épargne/Kraken")
    env.tx("2026-02-01", -50000, "VIR KRAKEN", "Épargne/Kraken")
    env.tx("2026-06-01", -10000, "VIR KRAKEN", "Épargne/Kraken")
    env.tx("2025-12-30", -70000, "VIR KRAKEN", "Épargne/Kraken")                            # autre année
    assert [f["amount"] for f in env.topic("ventes-cryptos")["facts"]] == ["600.00"]
    env.tx("2026-09-01", 12000, "VIR DE KRAKEN", "Épargne/Kraken")
    facts = env.topic("ventes-cryptos")["facts"]
    assert [f["amount"] for f in facts[:2]] == ["600.00", "120.00"]
    assert "signe d'une vente" in facts[2]["text"] and facts[2]["hint"] is True
    assert env.topic("ventes-cryptos")["group"] == "check"              # un indice ne remplace pas la réponse


def test_wallet_without_savings_category_says_so(env):
    env.wallet("solana", "Portefeuille fictif")
    facts = env.topic("ventes-cryptos")["facts"]
    assert len(facts) == 1 and facts[0]["amount"] is None and "Portefeuille fictif" in facts[0]["text"]


def test_staking_seen_in_the_readings_of_the_year(env):
    wallet = env.wallet("solana", "Portefeuille fictif")
    env.reading(wallet, "2025-12-30", ("stake", "VIEUX"))
    assert "VIEUX" not in str(env.topic("staking")["facts"])
    env.reading(wallet, "2026-12-01", ("stake", "SOL"), ("token", "USDC"))
    env.reading(wallet, "2026-12-02", ("stake", "SOL"))
    facts = env.topic("staking")["facts"]
    assert len(facts) == 1 and "SOL" in facts[0]["text"] and "USDC" not in facts[0]["text"]
    assert env.topic("staking")["uncertain"]


# --- Comptes reliés à la banque : seul le pays de l'IBAN sort ---------------------------------------------------------

def test_foreign_iban_is_to_declare_without_leaking_it(env):
    env.conn.execute("INSERT INTO bank_links(id, provider, session_id, aspsp_name, aspsp_country, valid_until, status, "
                     "created_at) VALUES (1, 'enablebanking', 's', 'Banque fictive', 'FR', '2027-01-01', 'active', 'x')")
    for uid, iban, name in (("u1", "FR7600000000000000000000142", "Courant"), ("u2", "DE00000000000000009876", "Néo"),
                            ("u3", "DE00000000000000009876", "Néo"), ("u4", None, "Sans IBAN")):
        env.conn.execute("INSERT INTO external_accounts(link_id, uid, iban, name) VALUES (1, ?, ?, ?)", (uid, iban, name))
    t = env.topic("compte-iban-etranger")
    assert t["group"] == "declare" and len(t["facts"]) == 1
    assert "Néo" in t["facts"][0]["text"] and "DE" in t["facts"][0]["text"]
    assert "1 compte" in env.topic("autres-comptes-etranger")["facts"][0]["text"]
    assert "9876" not in str(env.summary()) and "0142" not in str(env.summary())


# --- Dépenses à examiner -----------------------------------------------------------------------------------------------

def test_possible_donations_are_listed_as_operations_to_check(env):
    env.tx("2026-03-02", -3000, "PAIEMENT CB 0203 ASSO LES TILLEULS CARTE 0000")
    env.tx("2026-04-02", -5000, "PRLV SEPA Croix-Rouge française", "Cadeaux")
    env.tx("2026-05-02", -1000, "PRLV SEPA GARDONS LE CAP")                      # « DON » à l'intérieur d'un mot
    env.tx("2026-06-02", 4000, "VIR ASSOCIATION FICTIVE")                        # reçu, pas versé
    env.tx("2025-06-02", -4000, "ASSOCIATION FICTIVE")                           # autre année
    t = env.topic("dons")
    assert t["group"] == "expenses"
    assert [(o["date"], o["amount"]) for o in t["operations"]] == [("2026-04-02", "-50.00"), ("2026-03-02", "-30.00")]
    assert (t["operations_count"], t["operations_total"]) == (2, "-80.00")
    assert env.summary()["progress"]["total"] == 2


def test_internal_transfers_savings_and_excluded_labels_are_not_expenses(env):
    livret = env.account("LIVRET A")
    source = env.tx("2026-03-02", -3000, "VIR ASSOCIATION FICTIVE")
    env.tx("2026-03-02", 3000, "VIR ASSOCIATION FICTIVE", account=livret, mirror=source)
    env.tx("2026-04-02", -3000, "ASSOCIATION EPARGNE", "Épargne/Livret Bleu")
    env.tx("2026-05-02", -3000, "PRLV SYNDICAT DES EAUX")
    assert env.topic("dons")["operations"] == [] and env.topic("cotisation-syndicale")["operations"] == []


# --- Réponses, états et avancement -----------------------------------------------------------------------------------

def test_answers_sort_the_topics_and_are_kept(env):
    env.wallet("traderepublic", "Trade Republic CTO", "traderepublic:cto")
    assert env.topic("compte-trade-republic")["group"] == "check"
    assert env.mark("compte-trade-republic", "de").status_code == 200
    t = env.topic("compte-trade-republic")
    assert (t["group"], t["answer"]) == ("declare", "de") and "3916" in t["note"]
    env.mark("compte-trade-republic", "fr")
    assert env.topic("compte-trade-republic")["group"] == "nothing"
    env.mark("compte-trade-republic")                                            # réponse effacée
    assert env.topic("compte-trade-republic")["group"] == "check"
    assert env.conn.execute("SELECT COUNT(*) FROM tax_marks").fetchone()[0] == 0


def test_done_and_not_concerned_move_the_progress(env):
    env.wallet("kraken", "Kraken")
    total = env.summary()["progress"]["total"]
    env.mark("compte-kraken", status="done")
    s = env.summary()
    assert s["progress"] == {"done": 1, "total": total} and env.topic("compte-kraken")["group"] == "declare"
    env.mark("staking", status="not_concerned")
    assert env.summary()["progress"] == {"done": 1, "total": total - 1}
    assert env.topic("staking")["group"] == "nothing" and env.topic("staking")["status"] == "not_concerned"


def test_marks_belong_to_one_income_year(env):
    env.conn.execute("INSERT INTO tax_marks(income_year, topic, answer, status, updated_at) "
                     "VALUES (2025, 'dons', 'yes', 'done', 'x')")
    assert (env.topic("dons")["answer"], env.topic("dons")["status"]) == (None, None)


def test_answer_removed_from_the_rules_is_ignored(env):
    env.conn.execute("INSERT INTO tax_marks(income_year, topic, answer, status, updated_at) "
                     "VALUES (2026, 'dons', 'ancienne', NULL, 'x')")
    assert env.topic("dons")["answer"] is None and env.topic("dons")["group"] == "expenses"


def test_bad_marks_are_refused(env):
    assert env.mark("inconnue", "yes").status_code == 404
    r = env.mark("dons", "peut-être")
    assert r.status_code == 422 and "réponse" in r.json()["detail"]
    assert env.mark("dons", status="autre").status_code == 422
    assert env.client.put(f"{URL}/topics/dons", json={"answer": "yes"}).status_code == 403           # sans l'en-tête
    env.client.post("/api/logout", headers=H)
    assert env.client.get(f"{URL}/summary").status_code == 401


# --- Fraîcheur ----------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("today, level", [(date(2026, 12, 25), "ok"), (date(2027, 4, 1), "recheck"),
                                          (date(2028, 1, 1), "outdated")])
def test_summary_warns_when_the_information_gets_old(env, today, level):
    s = fiscal.summary(env.conn, latest(), today)
    assert s["freshness"] == level and {t["freshness"] for t in s["topics"]} == {level}
    assert s["verified_on"] == min(t["verified_on"] for t in s["topics"])


# --- Base de démonstration -------------------------------------------------------------------------------------------------

def test_demo_database_fills_every_group(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent.parent / "scripts"))
    import demo
    demo.build(tmp_path / "demo", today=TODAY)
    with TestClient(create_app(Settings(data_dir=tmp_path / "demo", password_hash=hash_password(PASSWORD)),
                               ["fiscalite"], start_mail_thread=False)):
        pass                                                       # le démarrage applique les règles de catégorie
    conn = connect(tmp_path / "demo" / "extranalyzer.db")
    topics = {t["id"]: t for t in fiscal.summary(conn, latest(), TODAY)["topics"]}
    conn.close()
    assert {t["group"] for t in topics.values()} == {"declare", "check", "expenses", "nothing"}
    assert {"compte-kraken", "ventes-cryptos", "staking", "compte-trade-republic", "pea", "livrets-exoneres"} <= set(topics)
    assert any(f["hint"] for f in topics["ventes-cryptos"]["facts"])
    assert topics["dons"]["operations_count"] >= 3 and topics["emploi-domicile"]["operations_count"] == 2
