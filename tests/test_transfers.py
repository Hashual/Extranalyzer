import pytest

from app.classify.pipeline import on_new_transactions
from app.classify.rules import apply_rules, create_rule, set_manual_category, sync_mirrors
from app.classify.transfers import classify_paired_sources, pair_internal_transfers
from app.classify.savings_target import savings_category_for_account
from app.store.db import connect


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    c.execute("INSERT INTO accounts(id, number, label, kind) VALUES (1, '1', 'CC', 'checking')")
    c.execute("INSERT INTO accounts(id, number, label, kind) VALUES (2, '2', 'LIV', 'savings')")
    c.execute("INSERT INTO accounts(id, number, label, kind) VALUES (3, '3', 'CC2', 'checking')")
    c.execute("INSERT INTO categories(id, name, kind) VALUES (1, 'Epargne', 'savings')")
    c.execute("INSERT INTO categories(id, name, kind) VALUES (2, 'Divers', 'expense')")
    yield c
    c.close()


def add_tx(conn, account_id, op_date, cents, label="VIREMENT"):
    n = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
    return conn.execute(
        "INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents) "
        "VALUES (?, ?, ?, ?, ?, ?)", (account_id, f"k{n}", op_date, label, label, cents)).lastrowid


def row(conn, tx_id):
    return conn.execute("SELECT mirror_of, category_id FROM transactions WHERE id = ?", (tx_id,)).fetchone()


def test_basic_pair(conn):
    out = add_tx(conn, 1, "2024-03-12", -10000)
    inn = add_tx(conn, 2, "2024-03-13", 10000)
    conn.execute("UPDATE transactions SET category_id = 1 WHERE id = ?", (out,))
    assert pair_internal_transfers(conn) == 1
    assert row(conn, inn) == (out, 1)
    assert row(conn, out)[0] is None
    assert pair_internal_transfers(conn) == 0          # jamais réapparié


def test_pair_savings_to_checking(conn):
    out = add_tx(conn, 2, "2024-03-12", -5000)
    inn = add_tx(conn, 1, "2024-03-12", 5000)
    assert pair_internal_transfers(conn) == 1
    assert row(conn, out)[0] == inn and row(conn, inn)[0] is None


def test_two_identical_transfers_same_day(conn):
    o1, o2 = add_tx(conn, 1, "2024-03-12", -100), add_tx(conn, 1, "2024-03-12", -100)
    i1, i2 = add_tx(conn, 2, "2024-03-12", 100), add_tx(conn, 2, "2024-03-12", 100)
    assert pair_internal_transfers(conn) == 2
    assert row(conn, i1)[0] == o1 and row(conn, i2)[0] == o2


def test_closest_date_then_smallest_id(conn):
    far = add_tx(conn, 1, "2024-03-13", -100)
    near = add_tx(conn, 1, "2024-03-10", -100)
    inn = add_tx(conn, 2, "2024-03-08", 100)
    assert pair_internal_transfers(conn) == 1
    assert row(conn, inn)[0] == near and row(conn, far)[0] is None


def test_equal_gap_takes_smallest_id(conn):
    first = add_tx(conn, 1, "2024-03-11", -100)
    second = add_tx(conn, 1, "2024-03-13", -100)
    inn = add_tx(conn, 2, "2024-03-12", 100)
    assert pair_internal_transfers(conn) == 1
    assert row(conn, inn)[0] == first and row(conn, second)[0] is None


def test_gap_limits(conn):
    add_tx(conn, 1, "2024-03-01", -100)
    add_tx(conn, 2, "2024-03-09", 100)
    add_tx(conn, 1, "2024-04-01", -300)
    add_tx(conn, 2, "2024-04-07", 300)                 # 6 jours
    assert pair_internal_transfers(conn) == 0
    ok = add_tx(conn, 1, "2024-03-20", -200)
    inn = add_tx(conn, 2, "2024-03-25", 200)
    assert pair_internal_transfers(conn) == 1
    assert row(conn, inn)[0] == ok


def test_two_checking_accounts_not_paired(conn):
    add_tx(conn, 1, "2024-03-12", -100)
    add_tx(conn, 3, "2024-03-12", 100)
    assert pair_internal_transfers(conn) == 0


def test_same_account_not_paired(conn):
    add_tx(conn, 2, "2024-03-12", -100)
    add_tx(conn, 2, "2024-03-12", 100)
    assert pair_internal_transfers(conn) == 0


def test_non_ok_section_excluded(conn):
    conn.execute("INSERT INTO documents(id, sha256, stored_path, parser, imported_at) "
                 "VALUES (1, 'x', 'p', 'cm', 'now')")
    conn.execute("INSERT INTO sections(id, document_id, account_id, statement_date, gap_cents, status, "
                 "content_hash) VALUES (1, 1, 2, '2024-03-31', 0, 'superseded', 'h')")
    add_tx(conn, 1, "2024-03-12", -100)
    inn = add_tx(conn, 2, "2024-03-12", 100)
    conn.execute("UPDATE transactions SET section_id = 1 WHERE id = ?", (inn,))
    assert pair_internal_transfers(conn) == 0


def test_apply_rules_skips_mirror_and_resyncs(conn):
    out = add_tx(conn, 1, "2024-03-12", -100, "VIR LIVRET")
    inn = add_tx(conn, 2, "2024-03-12", 100, "VIR LIVRET")
    conn.execute("UPDATE transactions SET mirror_of = ? WHERE id = ?", (out, inn))
    create_rule(conn, "VIR", "contains", 1, direction="debit")      # ne vise que la source
    assert row(conn, out)[1] == 1 and row(conn, inn)[1] == 1
    create_rule(conn, "VIR LIVRET", "contains", 2, direction="credit")  # viserait le miroir
    apply_rules(conn)
    assert row(conn, inn)[1] == 1                                    # le miroir suit sa source
    conn.execute("UPDATE transactions SET category_id = NULL WHERE id = ?", (out,))
    apply_rules(conn, [out])
    assert row(conn, inn)[1] == 1


def test_apply_rules_resync_follows_source_change(conn):
    out = add_tx(conn, 1, "2024-03-12", -100, "VIR LIVRET")
    inn = add_tx(conn, 2, "2024-03-12", 100, "AUTRE")
    conn.execute("UPDATE transactions SET mirror_of = ?, category_id = 1 WHERE id = ?", (out, inn))
    create_rule(conn, "VIR", "contains", 2, apply_to="all_non_manual")
    assert row(conn, out)[1] == 2 and row(conn, inn)[1] == 2


def test_set_manual_category_resyncs_mirror(conn):
    out = add_tx(conn, 1, "2024-03-12", -100)
    inn = add_tx(conn, 2, "2024-03-12", 100)
    conn.execute("UPDATE transactions SET mirror_of = ?, category_id = 1 WHERE id = ?", (out, inn))
    set_manual_category(conn, out, 2)
    assert row(conn, inn)[1] == 2
    set_manual_category(conn, out, None)            # retombe sur l'appariement : Épargne / Liv
    livret = savings_category_for_account(conn, 2)
    assert row(conn, out)[1] == livret and row(conn, inn)[1] == livret


def test_pipeline(conn):
    create_rule(conn, "VIR", "contains", 1, direction="debit")
    out = add_tx(conn, 1, "2024-03-12", -100, "VIR LIVRET")
    inn = add_tx(conn, 2, "2024-03-13", 100, "VIR RECU")
    on_new_transactions(conn, [out, inn])
    assert row(conn, inn) == (out, 1) and row(conn, out) == (None, 1)


def test_apply_rules_never_touches_mirror_directly(conn):
    out = add_tx(conn, 1, "2024-03-12", -100, "AAA")
    inn = add_tx(conn, 2, "2024-03-12", 100, "ZZZ")
    conn.execute("UPDATE transactions SET mirror_of = ?, category_id = 1 WHERE id = ?", (out, inn))
    conn.execute("UPDATE transactions SET category_id = 1 WHERE id = ?", (out,))
    conn.execute("INSERT INTO rules(pattern, match, category_id, priority) VALUES ('ZZZ', 'contains', 2, 10)")
    apply_rules(conn, [inn])
    assert row(conn, inn)[1] == 1


def test_manual_category_on_mirror_redirects_to_source(conn):
    out = add_tx(conn, 1, "2024-03-12", -100)
    inn = add_tx(conn, 2, "2024-03-12", 100)
    conn.execute("UPDATE transactions SET mirror_of = ?, category_id = 1 WHERE id = ?", (out, inn))
    set_manual_category(conn, inn, 2)
    flags = lambda i: conn.execute("SELECT manual, category_id FROM transactions WHERE id = ?", (i,)).fetchone()
    assert flags(out) == (1, 2) and flags(inn) == (0, 2)
    assert conn.execute("SELECT COUNT(*) FROM manual_overrides").fetchone()[0] == 1
    assert conn.execute("SELECT tx_key FROM manual_overrides").fetchone()[0] ==         conn.execute("SELECT tx_key FROM transactions WHERE id = ?", (out,)).fetchone()[0]
    set_manual_category(conn, inn, None)
    livret = savings_category_for_account(conn, 2)      # retombe sur l'appariement
    assert flags(out) == (0, livret) and flags(inn) == (0, livret)
    assert conn.execute("SELECT COUNT(*) FROM manual_overrides").fetchone()[0] == 0


# --- classement des sources appariées en Épargne / livret ---

def _savings_setup(conn, label="LIVRET BLEU", children=("Livret Bleu", "CEL")):
    conn.execute("INSERT INTO accounts(id, number, label, kind) VALUES (10, '10', ?, 'savings')", (label,))
    for name in children:
        conn.execute("INSERT INTO categories(name, parent_id, kind) VALUES (?, 1, 'savings')", (name,))
    out = add_tx(conn, 1, "2024-03-12", -100)
    inn = add_tx(conn, 10, "2024-03-12", 100)
    assert pair_internal_transfers(conn) == 1
    return out, inn


def _cat_name(conn, tx_id):
    return conn.execute("SELECT c.name FROM transactions t JOIN categories c ON c.id = t.category_id "
                        "WHERE t.id = ?", (tx_id,)).fetchone()[0]


def _by(conn, tx_id):
    return conn.execute("SELECT classified_by FROM transactions WHERE id = ?", (tx_id,)).fetchone()[0]


def test_paired_source_gets_livret_category(conn):
    out, inn = _savings_setup(conn)
    assert classify_paired_sources(conn) == 1
    assert _cat_name(conn, out) == "Livret Bleu" and _by(conn, out) == "pair"
    sync_mirrors(conn)
    assert _cat_name(conn, inn) == "Livret Bleu" and _by(conn, inn) == "pair"
    assert classify_paired_sources(conn) == 0


def test_cel_alias(conn):
    out, _ = _savings_setup(conn, label="Épargne Logement")
    classify_paired_sources(conn)
    assert _cat_name(conn, out) == "CEL"


def test_unknown_savings_account_creates_subcategory_once(conn):
    _savings_setup(conn, label="LIVRET A", children=())
    first = savings_category_for_account(conn, 10)
    assert savings_category_for_account(conn, 10) == first
    rows = conn.execute("SELECT name, parent_id, kind FROM categories WHERE name = 'Livret A'").fetchall()
    assert rows == [("Livret A", 1, "savings")]
    classify_paired_sources(conn)
    assert conn.execute("SELECT COUNT(*) FROM categories WHERE name = 'Livret A'").fetchone()[0] == 1


def test_root_created_when_missing(tmp_path):
    c = connect(tmp_path / "r.db")
    c.execute("INSERT INTO accounts(id, number, label, kind) VALUES (1, '1', 'LIVRET JEUNE', 'savings')")
    cat = savings_category_for_account(c, 1)
    assert c.execute("SELECT c.name, p.name, p.kind FROM categories c JOIN categories p ON p.id = c.parent_id "
                     "WHERE c.id = ?", (cat,)).fetchone() == ("Livret Jeune", "Épargne", "savings")
    c.close()


def test_rule_category_blocks_pair_classification(conn):
    out, inn = _savings_setup(conn)
    create_rule(conn, "VIREMENT", "contains", 2, direction="debit")
    assert classify_paired_sources(conn) == 0
    assert row(conn, out)[1] == 2 and _by(conn, out) == "rule"


def test_manual_source_untouched(conn):
    out, inn = _savings_setup(conn)
    set_manual_category(conn, out, 2)
    assert classify_paired_sources(conn) == 0
    assert row(conn, out)[1] == 2 and _by(conn, out) == "manual"


def test_pair_sets_classified_by_on_mirror(conn):
    out = add_tx(conn, 1, "2024-03-12", -100)
    inn = add_tx(conn, 2, "2024-03-12", 100)
    conn.execute("UPDATE transactions SET category_id = 1, classified_by = 'rule' WHERE id = ?", (out,))
    pair_internal_transfers(conn)
    assert _by(conn, inn) == "pair"
    out2 = add_tx(conn, 1, "2024-04-12", -200)
    inn2 = add_tx(conn, 2, "2024-04-12", 200)
    pair_internal_transfers(conn)
    assert row(conn, inn2) == (out2, None) and _by(conn, inn2) is None


def test_sync_mirrors_clears_model_fields(conn):
    out = add_tx(conn, 1, "2024-03-12", -100)
    inn = add_tx(conn, 2, "2024-03-12", 100)
    conn.execute("UPDATE transactions SET mirror_of = ?, confidence = 0.9, suggested_category_id = 2, "
                 "suggestion_reason = 'x' WHERE id = ?", (out, inn))
    sync_mirrors(conn)
    assert conn.execute("SELECT confidence, suggested_category_id, suggestion_reason FROM transactions "
                        "WHERE id = ?", (inn,)).fetchone() == (None, None, None)


def test_subcategory_match_is_whole_word(conn):
    out, _ = _savings_setup(conn, label="LIVRET A M MARCEL X")       # « MARCEL » contient « CEL »
    classify_paired_sources(conn)
    assert _cat_name(conn, out) == "Livret A M Marcel X"


def test_alias_match_is_whole_word(tmp_path):
    c = connect(tmp_path / "w.db")
    c.execute("INSERT INTO accounts(id, number, label, kind) VALUES (1, '1', 'PLAN EPARGNE LOGEMENTS', 'savings')")
    c.execute("INSERT INTO accounts(id, number, label, kind) VALUES (2, '2', 'COMPTE EPARGNE LOGEMENT', 'savings')")
    name = lambda i: c.execute("SELECT name FROM categories WHERE id = ?", (i,)).fetchone()[0]
    assert name(savings_category_for_account(c, 1)) == "Plan Epargne Logements"
    assert name(savings_category_for_account(c, 2)) == "CEL"
    c.close()


def test_mirror_leg_loses_manual_flag_but_keeps_its_override(conn):
    out = add_tx(conn, 1, "2024-03-12", -10000)
    inn = add_tx(conn, 2, "2024-03-13", 10000)
    set_manual_category(conn, inn, 2, reclassify_after=False)     # avant appariement : décision sur le livret
    assert conn.execute("SELECT manual, classified_by FROM transactions WHERE id = ?", (inn,)).fetchone() == (
        1, "manual")
    assert pair_internal_transfers(conn) == 1
    sync_mirrors(conn)
    assert conn.execute("SELECT manual, mirror_of, classified_by FROM transactions WHERE id = ?",
                        (inn,)).fetchone() == (0, out, None)
    assert conn.execute("SELECT COUNT(*) FROM manual_overrides").fetchone()[0] == 1


@pytest.mark.parametrize("label", ["LIVRET BLEU (M X)", "LIVRET A."])
def test_savings_category_idempotent_with_punctuated_label(tmp_path, label):
    c = connect(tmp_path / "p.db")
    c.execute("INSERT INTO accounts(id, number, label, kind) VALUES (1, '1', ?, 'savings')", (label,))
    first = savings_category_for_account(c, 1)
    assert savings_category_for_account(c, 1) == first
    assert c.execute("SELECT COUNT(*) FROM categories WHERE parent_id IS NOT NULL").fetchone()[0] == 1
    c.close()


def test_savings_category_reuses_existing_child_with_same_folded_name(conn):
    conn.execute("INSERT INTO accounts(id, number, label, kind) VALUES (10, '10', 'LIVRET A.', 'savings')")
    existing = conn.execute("INSERT INTO categories(name, parent_id, kind) VALUES ('livret a.', 1, 'savings')"
                            ).lastrowid
    assert savings_category_for_account(conn, 10) == existing


# --- libellés incompatibles, meilleure paire d'abord ---

def test_card_or_cash_operation_never_takes_the_savings_leg(conn):
    """Un retrait de même montant, plus ancien que le virement, ne lui prend pas sa jambe sur le livret."""
    cash = add_tx(conn, 1, "2024-01-03", -5000, "RETRAIT DAB VILLE")
    out = add_tx(conn, 1, "2024-01-05", -5000, "VIR LIVRET BLEU")
    inn = add_tx(conn, 2, "2024-01-05", 5000, "VIR RECU")
    assert pair_internal_transfers(conn) == 1
    assert row(conn, inn)[0] == out
    assert conn.execute("SELECT 1 FROM transactions WHERE mirror_of = ?", (cash,)).fetchone() is None


@pytest.mark.parametrize("label", [
    "PAIEMENT CB VILLE CHAUSSURES", "PAIEMENT PSC VILLE", "PAIEMENT MOB VILLE", "CB MARCHE", "RETRAIT DAB VILLE",
    "DAB VILLE", "PRLV SEPA ASSUREUR", "PRELEVEMENT ASSUREUR", "PRÉLÈVEMENT ASSUREUR", "CHEQUE 12", "Chèque 12",
    "F COTIS CARTE"])
def test_incompatible_label_is_not_an_internal_transfer(conn, label):
    add_tx(conn, 1, "2024-01-05", -5000, label)
    add_tx(conn, 2, "2024-01-09", 5000, "VIR DE MAMIE")
    assert pair_internal_transfers(conn) == 0


@pytest.mark.parametrize("label", ["VIR LIVRET", "CBL SERVICES VIREMENT", "DABO TRANSFERT", "EPARGNE CHEQUE"])
def test_compatible_label_is_still_paired(conn, label):
    """Seul un mot entier en tête de libellé écarte une opération ; un libellé inconnu reste appariable."""
    out = add_tx(conn, 1, "2024-01-05", -5000, label)
    inn = add_tx(conn, 2, "2024-01-05", 5000, "RETRAIT")          # le libellé du livret ne compte pas
    assert pair_internal_transfers(conn) == 1
    assert row(conn, inn)[0] == out


def test_closest_pair_wins_over_the_oldest_operation(conn):
    """Libellés d'une autre banque, que rien n'écarte : la paire la plus proche passe quand même d'abord."""
    other = add_tx(conn, 1, "2024-01-03", -5000, "ACHAT VILLE")
    out = add_tx(conn, 1, "2024-01-05", -5000, "TRANSFERT")
    inn = add_tx(conn, 2, "2024-01-05", 5000, "TRANSFERT RECU")
    assert pair_internal_transfers(conn) == 1
    assert row(conn, inn)[0] == out and row(conn, other)[0] is None


@pytest.mark.parametrize("by", ["rule", "manual"])
def test_source_classified_as_expense_is_paired_last(conn, by):
    """Une dépense décidée par une règle ou à la main ne prend la jambe du livret que faute de mieux."""
    spent = add_tx(conn, 1, "2024-01-05", -5000, "ACHAT VILLE")
    conn.execute("UPDATE transactions SET category_id = 2, classified_by = ?, manual = ? WHERE id = ?",
                 (by, int(by == "manual"), spent))
    out = add_tx(conn, 1, "2024-01-07", -5000, "TRANSFERT")
    inn = add_tx(conn, 2, "2024-01-05", 5000, "TRANSFERT RECU")
    assert pair_internal_transfers(conn) == 1
    assert row(conn, inn)[0] == out
    conn.execute("UPDATE transactions SET mirror_of = NULL")
    conn.execute("DELETE FROM transactions WHERE id = ?", (out,))
    assert pair_internal_transfers(conn) == 1
    assert row(conn, inn)[0] == spent


def test_only_a_source_kept_out_of_savings_is_paired_last(conn):
    """Un revenu décidé par une règle passe aussi en dernier ; un classement en épargne ne pénalise pas."""
    conn.execute("INSERT INTO categories(id, name, kind) VALUES (3, 'Revenus', 'income')")
    refund = add_tx(conn, 1, "2024-01-05", 5000, "TRANSFERT DE TIERS")
    back = add_tx(conn, 1, "2024-01-07", 5000, "TRANSFERT")
    taken = add_tx(conn, 2, "2024-01-05", -5000, "TRANSFERT EMIS")
    other = add_tx(conn, 1, "2024-02-06", -7000, "TRANSFERT")
    saved = add_tx(conn, 1, "2024-02-05", -7000, "TRANSFERT")
    put = add_tx(conn, 2, "2024-02-05", 7000, "TRANSFERT RECU")
    conn.execute("UPDATE transactions SET category_id = 3, classified_by = 'rule' WHERE id = ?", (refund,))
    conn.execute("UPDATE transactions SET category_id = 1, classified_by = 'rule' WHERE id = ?", (saved,))
    assert pair_internal_transfers(conn) == 2
    assert row(conn, taken)[0] == back and row(conn, refund)[0] is None
    assert row(conn, put)[0] == saved and row(conn, other)[0] is None


def test_pairing_does_not_depend_on_a_model_guess(conn):
    """Appariement > modèle : une dépense seulement devinée ne change pas l'ordre des paires."""
    first = add_tx(conn, 1, "2024-01-05", -5000, "TRANSFERT")
    conn.execute("UPDATE transactions SET category_id = 2, classified_by = 'model' WHERE id = ?", (first,))
    add_tx(conn, 1, "2024-01-05", -5000, "TRANSFERT")
    inn = add_tx(conn, 2, "2024-01-05", 5000, "TRANSFERT RECU")
    assert pair_internal_transfers(conn) == 1
    assert row(conn, inn)[0] == first


# --- Livret alimenté par prélèvement ----------------------------------------------------------------------

def _direct_debit(conn):
    """Prélèvement de 150 € qui alimente le livret, apparié comme le faisait l'ancienne version."""
    out = add_tx(conn, 1, "2024-01-05", -15000, "PRLV SEPA BANQUE ZED VERSEMENT")
    inn = add_tx(conn, 2, "2024-01-06", 15000, "VERSEMENT RECU")
    conn.execute("UPDATE transactions SET mirror_of = ?, classified_by = 'pair' WHERE id = ?", (out, inn))
    return out, inn


def test_direct_debit_classified_as_savings_by_a_rule_stays_paired(conn):
    out, inn = _direct_debit(conn)
    rule = create_rule(conn, "BANQUE ZED", "contains", 1)
    assert row(conn, inn) == (out, 1) and row(conn, out) == (None, 1)
    on_new_transactions(conn, [])
    assert row(conn, inn) == (out, 1)
    conn.execute("UPDATE transactions SET rule_id = NULL WHERE rule_id = ?", (rule,))
    conn.execute("DELETE FROM rules WHERE id = ?", (rule,))
    on_new_transactions(conn, [])                       # la règle disparaît : une seule passe suffit
    first = [row(conn, i) for i in (out, inn)]
    on_new_transactions(conn, [])
    assert first == [row(conn, i) for i in (out, inn)] == [(None, None), (None, None)]


def test_direct_debit_classified_as_savings_by_hand_is_paired_again(conn):
    out, inn = _direct_debit(conn)
    on_new_transactions(conn, [])
    assert row(conn, inn)[0] is None                    # libellé de prélèvement, et rien ne dit que c'est de l'épargne
    set_manual_category(conn, out, 1)
    on_new_transactions(conn, [])
    assert row(conn, inn) == (out, 1)


def test_real_transfer_wins_over_a_direct_debit_classified_as_savings(conn):
    debit = add_tx(conn, 1, "2024-01-06", -15000, "PRLV SEPA ASSURANCE VIE")
    out = add_tx(conn, 1, "2024-01-05", -15000, "VIR LIVRET")
    inn = add_tx(conn, 2, "2024-01-06", 15000, "VIR RECU")
    set_manual_category(conn, debit, 1)
    on_new_transactions(conn, [])
    assert row(conn, inn)[0] == out
