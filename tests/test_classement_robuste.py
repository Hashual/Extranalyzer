"""Classement : paires devenues fausses, index du modèle par libellé distinct, catégories liées à un portefeuille
(données fictives)."""
import calendar
import random
from collections import Counter
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.analytics.periods import Period
from app.analytics.totals import totals
from app.auth import hash_password
from app.classify import model
from app.classify.model import Example, build_index, predict
from app.classify.normalize import normalize_label
from app.classify.pipeline import reclassify
from app.classify.rules import create_rule, set_manual_category
from app.classify.transfers import undo_invalid_pairs
from app.config import Settings
from app.main import create_app
from app.sources.solana.wallets import overview
from app.store.db import connect

JAN = Period(date(2026, 1, 1), date(2026, 1, calendar.monthrange(2026, 1)[1]))


# --- virements internes : paires devenues fausses ---

@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.delenv("EXTRANALYZER_AUTO_THRESHOLD", raising=False)
    c = connect(tmp_path / "t.db")
    c.executescript("""
        INSERT INTO accounts(id, number, label, kind) VALUES
            (1, '1', 'CC', 'checking'), (2, '2', 'LIVRET BLEU', 'savings'), (3, '3', 'CC2', 'checking');
        INSERT INTO categories(id, name, parent_id, kind) VALUES
            (1, 'Épargne', NULL, 'savings'), (2, 'Livret Bleu', 1, 'savings'), (3, 'Divers', NULL, 'expense'),
            (4, 'Revenus', NULL, 'income');
    """)
    yield c
    c.close()


def add_tx(conn, day, cents, label, account_id=1):
    n = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
    return conn.execute(
        "INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents) "
        "VALUES (?, ?, ?, ?, ?, ?)", (account_id, f"k{n}", day, label, normalize_label(label), cents)).lastrowid


def link(conn, mirror, source):
    """Paire faite par une version précédente : la source en Épargne, la jambe miroir qui la suit."""
    conn.execute("UPDATE transactions SET category_id = 2, classified_by = 'pair' WHERE id = ? AND manual = 0",
                 (source,))
    conn.execute("UPDATE transactions SET mirror_of = ?, manual = 0, classified_by = 'pair', category_id = "
                 "(SELECT category_id FROM transactions WHERE id = ?) WHERE id = ?", (source, source, mirror))


def state(conn, tx_id):
    return conn.execute("SELECT mirror_of, category_id, classified_by, manual FROM transactions WHERE id = ?",
                        (tx_id,)).fetchone()


def money(conn, accounts=None):
    t = totals(conn, JAN, accounts)
    return str(t.expenses), str(t.savings_net)


def assert_stable(conn):
    before = conn.execute("SELECT * FROM transactions ORDER BY id").fetchall()
    conn.execute("CREATE TEMP TABLE written(id INTEGER)")
    conn.execute("CREATE TEMP TRIGGER log_update AFTER UPDATE ON transactions "
                 "BEGIN INSERT INTO written VALUES (new.id); END")
    reclassify(conn)
    assert conn.execute("SELECT id FROM written").fetchall() == []
    assert conn.execute("SELECT * FROM transactions ORDER BY id").fetchall() == before


def test_cash_withdrawal_and_transfer_of_the_same_amount(conn):
    """Le cas signalé : 50 € retirés, 50 € virés au livret deux jours après, virement classé par une règle."""
    create_rule(conn, "VIR LIVRET", "contains", 2)
    cash = add_tx(conn, "2026-01-03", -5000, "RETRAIT DAB VILLE")
    out = add_tx(conn, "2026-01-05", -5000, "VIR LIVRET BLEU")
    inn = add_tx(conn, "2026-01-05", 5000, "VIR RECU", 2)
    reclassify(conn)
    assert state(conn, inn)[0] == out and state(conn, cash)[1] is None
    assert money(conn) == ("50.00", "50.00")


def test_old_wrong_pair_is_undone_and_redone_in_one_pass(conn):
    cash = add_tx(conn, "2026-01-03", -5000, "RETRAIT DAB VILLE")
    out = add_tx(conn, "2026-01-05", -5000, "VIR LIVRET BLEU")
    inn = add_tx(conn, "2026-01-05", 5000, "VIR RECU", 2)
    set_manual_category(conn, out, 2, reclassify_after=False)
    link(conn, inn, cash)
    assert money(conn) == ("0.00", "100.00")
    reclassify(conn)
    assert state(conn, cash) == (None, None, None, 0)
    assert state(conn, inn) == (out, 2, "pair", 0)
    assert money(conn) == ("50.00", "50.00")
    assert_stable(conn)


def test_undone_pair_gives_the_manual_decision_back_to_the_savings_leg(conn):
    spent = add_tx(conn, "2026-01-05", -7000, "PAIEMENT CB VILLE CHAUSSURES")
    gift = add_tx(conn, "2026-01-09", 7000, "VIR DE MAMIE", 2)
    set_manual_category(conn, gift, 4, reclassify_after=False)
    link(conn, gift, spent)                                       # la décision reste dans manual_overrides
    reclassify(conn)
    assert state(conn, gift) == (None, 4, "manual", 1)
    assert state(conn, spent) == (None, None, None, 0)
    assert money(conn) == ("70.00", "0.00")
    assert_stable(conn)


def test_undone_pair_lets_rules_and_decisions_apply_in_the_same_pass(conn):
    create_rule(conn, "VIR DE MAMIE", "contains", 4)
    spent = add_tx(conn, "2026-01-05", -7000, "PAIEMENT CB VILLE CHAUSSURES")
    gift = add_tx(conn, "2026-01-09", 7000, "VIR DE MAMIE", 2)
    set_manual_category(conn, spent, 3, reclassify_after=False)
    link(conn, gift, spent)
    reclassify(conn)
    assert state(conn, spent) == (None, 3, "manual", 1)
    assert state(conn, gift) == (None, 4, "rule", 0)
    assert_stable(conn)


def test_valid_pairs_are_left_alone(conn):
    out = add_tx(conn, "2026-01-05", -5000, "VIR LIVRET BLEU")
    inn = add_tx(conn, "2026-01-05", 5000, "VIR RECU", 2)
    back = add_tx(conn, "2026-01-20", 3000, "VIR DEPUIS LIVRET")
    taken = add_tx(conn, "2026-01-20", -3000, "RETRAIT", 2)       # libellé du livret : ne compte pas
    reclassify(conn)
    assert undo_invalid_pairs(conn) == 0
    assert state(conn, inn)[0] == out and state(conn, taken)[0] == back


def test_account_back_to_checking_loses_its_ghost_savings(conn):
    """Compte passé en épargne puis remis en courant : ses virements ne comptent plus comme épargne."""
    out = add_tx(conn, "2026-01-05", -40000, "VIR VERS CC2")
    inn = add_tx(conn, "2026-01-06", 40000, "VIR RECU", 3)
    conn.execute("UPDATE accounts SET kind = 'savings' WHERE id = 3")
    reclassify(conn)
    assert state(conn, inn)[0] == out and money(conn) == ("0.00", "400.00")
    conn.execute("UPDATE accounts SET kind = 'checking' WHERE id = 3")
    reclassify(conn)
    assert state(conn, out) == (None, None, None, 0) and state(conn, inn) == (None, None, None, 0)
    assert money(conn) == ("400.00", "0.00")                      # visible dans « À classer », comme avant
    assert_stable(conn)


def test_pair_between_two_savings_accounts_is_undone(conn):
    """Le compte source est devenu un livret : la paire n'a plus de jambe courante."""
    out = add_tx(conn, "2026-01-05", -40000, "VIR VERS LIVRET", 3)
    inn = add_tx(conn, "2026-01-06", 40000, "VIR RECU", 2)
    reclassify(conn)
    assert state(conn, inn)[0] == out
    conn.execute("UPDATE accounts SET kind = 'savings' WHERE id = 3")
    reclassify(conn)
    assert state(conn, out)[:3] == (None, None, None) and state(conn, inn)[:3] == (None, None, None)


# --- modèle : index par libellé distinct, à résultat identique ---

class ReferenceIndex(model.Index):
    """Calcul d'avant l'optimisation : un vecteur et une entrée par exemple."""

    def __init__(self, examples):
        self._n = len(examples)
        self._examples = list(examples)
        self._cache = {}
        grams = [model._trigrams(e.label_norm) for e in self._examples]
        self._df = Counter()
        for g in grams:
            self._df.update(g.keys())
        self._inverted = {1: {}, -1: {}}
        for pos, (example, g) in enumerate(zip(self._examples, grams)):
            sign = model._sign(example.amount_cents)
            if sign:
                for gram, weight in self._vectorize(g).items():
                    self._inverted[sign].setdefault(gram, []).append((pos, weight))

    def _neighbours(self, label_norm, sign):
        dots = {}
        for gram, qw in self._vectorize(model._trigrams(label_norm)).items():
            for pos, w in self._inverted[sign].get(gram, ()):
                dots[pos] = dots.get(pos, 0.0) + qw * w
        scored = [(sim, pos) for pos, sim in dots.items() if sim >= model.MIN_SIMILARITY]
        scored.sort(key=lambda t: (-round(t[0], 12), t[1]))
        return [(sim, self._examples[pos]) for sim, pos in scored[:model.K]]


def _operations(rng, n):
    """Libellés proches des vrais : quelques commerces très fréquents, des numéros, des virements, des montants nuls."""
    words = ["".join(rng.choice("BCDFGLMNPRST") + rng.choice("AEIOU") for _ in range(rng.randint(2, 4)))
             for _ in range(250)]
    shops = [f"PAIEMENT CB {rng.choice(words[:30])} {rng.choice(words)}" for _ in range(120)]
    out = []
    for _ in range(n):
        draw = rng.random()
        if draw < 0.15:
            label = f"VIR DE {rng.choice(words)} {rng.choice(words)}"
        elif draw < 0.17:
            label = str(rng.randint(1000, 99999))                 # aucun trigramme
        else:
            label = shops[min(int(rng.paretovariate(0.8)) - 1, len(shops) - 1)]
            if rng.random() < 0.15:
                label += f" {rng.randint(100, 9999)}"
        cents = 0 if rng.random() < 0.03 else rng.choice([-1, -1, -1, 1]) * rng.randint(100, 90000)
        out.append(Example(label, cents, rng.randint(1, 3), rng.randint(1, 12), trusted=rng.random() < 0.9))
    return out


@pytest.mark.parametrize("seed", range(4))
def test_index_by_distinct_label_gives_strictly_equal_predictions(seed):
    rng = random.Random(seed)
    examples = _operations(rng, 900)
    index, reference = build_index(examples), ReferenceIndex(examples)
    queries = [(e.label_norm, e.amount_cents, e.account_id) for e in _operations(rng, 300) + examples[:200]]
    for label, cents, account in queries:
        assert index.neighbours(label, cents) == reference.neighbours(label, cents)       # flottants compris
        assert predict(index, label, cents, account) == predict(reference, label, cents, account)


def test_index_size_follows_distinct_labels_not_operations():
    """Garde sur le coût, sans mesure de temps : 5 000 opérations d'un même libellé ne font qu'une entrée."""
    index = build_index([Example("PAIEMENT CB VILLE LIDL", -1000 - i, 1, 1) for i in range(5000)])
    assert {len(entries) for entries in index._inverted[-1].values()} == {1}
    assert len(index.neighbours("PAIEMENT CB VILLE LIDL", -1)) == model.K


# --- catégories liées à un portefeuille ---

PASSWORD = "mot-de-passe-test"
H = {"X-Extranalyzer": "1"}


@pytest.fixture
def api(tmp_path):
    settings = Settings(data_dir=tmp_path / "data", password_hash=hash_password(PASSWORD), max_upload_mb=1)
    client = TestClient(create_app(settings))
    assert client.post("/api/login", json={"password": PASSWORD}, headers=H).status_code == 200
    c = connect(settings.data_dir / "extranalyzer.db")
    c.execute("INSERT INTO accounts(id, number, label, kind) VALUES (1, 'A1', 'Courant fictif', 'checking')")
    root = c.execute("SELECT id FROM categories WHERE parent_id IS NULL AND kind = 'savings'").fetchone()[0]
    cat = {name: c.execute("INSERT INTO categories(name, parent_id, kind) VALUES (?, ?, 'savings')",
                           (name, root)).lastrowid for name in ("Coffre", "Coffre bis", "Autre coffre")}
    c.execute("INSERT INTO wallets(id, address, label, savings_category_id, created_at) "
              "VALUES (1, 'adresse-fictive-1', 'Coffre', ?, '2026-01-01')", (cat["Coffre"],))
    c.commit()
    yield client, c, cat
    c.close()


def wallet_category(conn, wallet_id=1):
    return conn.execute("SELECT savings_category_id FROM wallets WHERE id = ?", (wallet_id,)).fetchone()[0]


def test_deleting_a_wallet_category_moves_the_wallet_link(api):
    client, conn, cat = api
    for day, cents in (("2026-01-05", -10000), ("2026-01-09", -5000)):
        set_manual_category(conn, add_tx(conn, day, cents, "VIR COFFRE"), cat["Coffre"], reclassify_after=False)
    conn.commit()
    r = client.delete(f"/api/tabs/categories/{cat['Coffre']}", params={"move_to": cat["Coffre bis"]}, headers=H)
    assert r.status_code == 200, r.text
    assert r.json() == {"moved": {"transactions": 2, "rules": 0, "overrides": 2, "wallets": 1}}
    assert wallet_category(conn) == cat["Coffre bis"]
    wallet = overview(conn)["wallets"][0]
    assert str(wallet["net_deposited"]) == "150.00"


def test_wallet_category_without_operation_needs_a_destination(api):
    client, conn, cat = api
    detail = client.get(f"/api/tabs/categories/{cat['Coffre']}", params={"start": "2026-01-01", "end": "2026-01-31"})
    assert detail.json()["usage"] == {"transactions": 0, "rules": 0, "overrides": 0, "wallets": 1}
    r = client.delete(f"/api/tabs/categories/{cat['Coffre']}", headers=H)
    assert r.status_code == 409
    assert r.json()["detail"] == ("« Coffre » est utilisée (0 opération, 0 règle, 0 reclassement manuel et "
                                  "1 portefeuille) : choisissez une catégorie vers laquelle les déplacer")
    assert wallet_category(conn) == cat["Coffre"]
    r = client.delete(f"/api/tabs/categories/{cat['Coffre']}", params={"move_to": cat["Coffre bis"]}, headers=H)
    assert r.status_code == 200 and wallet_category(conn) == cat["Coffre bis"]


def test_two_wallets_are_not_merged_into_one_category(api):
    """« Versé » se lit sur la catégorie : deux portefeuilles sur la même compteraient chaque versement deux fois."""
    client, conn, cat = api
    conn.execute("INSERT INTO wallets(id, address, label, savings_category_id, created_at) "
                 "VALUES (2, 'adresse-fictive-2', 'Autre coffre', ?, '2026-01-01')", (cat["Autre coffre"],))
    conn.commit()
    r = client.delete(f"/api/tabs/categories/{cat['Coffre']}", params={"move_to": cat["Autre coffre"]}, headers=H)
    assert r.status_code == 409 and "autre portefeuille" in r.json()["detail"]
    assert (wallet_category(conn, 1), wallet_category(conn, 2)) == (cat["Coffre"], cat["Autre coffre"])
    # une catégorie sans portefeuille peut, elle, rejoindre celle d'un portefeuille
    r = client.delete(f"/api/tabs/categories/{cat['Coffre bis']}", params={"move_to": cat["Coffre"]}, headers=H)
    assert r.status_code == 200, r.text


# --- noms réservés ---

@pytest.mark.parametrize("name", ["À classer", "a CLASSER", "Virements internes (non classés)"])
def test_a_root_cannot_take_the_name_of_an_unclassified_line(api, name):
    """Les analyses affichent ces lignes à côté des vraies racines : deux parts de même nom seraient confondues."""
    client, conn, cat = api
    r = client.post("/api/tabs/categories", json={"name": name, "kind": "expense"}, headers=H)
    assert r.status_code == 409 and "réservé" in r.json()["detail"], r.text
    root = conn.execute("SELECT id FROM categories WHERE name = 'Courses' AND parent_id IS NULL").fetchone()[0]
    r = client.patch(f"/api/tabs/categories/{root}", json={"name": name}, headers=H)
    assert r.status_code == 409 and "réservé" in r.json()["detail"], r.text
    # sans danger pour une sous-catégorie : elle n'apparaît jamais à côté d'elles
    r = client.post("/api/tabs/categories", json={"name": name, "parent_id": root}, headers=H)
    assert r.status_code == 201, r.text


def test_an_old_category_with_a_reserved_name_can_still_be_renamed(api):
    client, conn, _ = api
    old = conn.execute("INSERT INTO categories(name, kind) VALUES ('À classer', 'expense')").lastrowid
    conn.commit()
    r = client.patch(f"/api/tabs/categories/{old}", json={"name": "À trier"}, headers=H)
    assert r.status_code == 200, r.text
