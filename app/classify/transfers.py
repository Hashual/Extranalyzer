"""Appariement des virements internes entre compte courant et compte d'épargne.

Ne valide pas : l'appelant possède la transaction.
"""
import re
import sqlite3
from datetime import date

from app.classify.rules import sync_mirrors
from app.classify.savings_target import savings_category_for_account
from app.store.repo import fold

MAX_GAP_DAYS = 5
# Débuts de libellé (sans accents) qui ne sont jamais ceux d'un virement : carte, espèces, prélèvement, chèque,
# cotisation. Un libellé inconnu (autre banque) reste appariable : l'ordre des paires fait alors le tri. Un livret peut
# aussi être alimenté par prélèvement : une règle ou l'utilisateur le dit en classant l'opération en Épargne.
_NOT_A_TRANSFER = re.compile(r"(PAIEMENT (CB|PSC|MOB)|CB|RETRAIT|DAB|PRLV|PRELEVEMENT|CHEQUE|F COTIS)\b")


def _may_be_transfer(label_norm: str) -> bool:
    return _NOT_A_TRANSFER.match(fold(label_norm)) is None


def undo_invalid_pairs(conn: sqlite3.Connection) -> int:
    """Défait les paires qui n'en sont pas ou plus ; renvoie leur nombre.

    Concerne une source au libellé impossible (paire faite avant ce contrôle) et un compte dont le type a changé :
    la paire n'a plus exactement une jambe sur un livret. La jambe miroir retrouve sa décision manuelle. À appeler
    avant les règles : elles remettent à classer une source restée sans miroir, et une seule passe suffit alors.
    """
    rows = conn.execute(
        "SELECT m.id, ma.kind, sa.kind, s.label_norm, o.category_id, "
        "s.classified_by IN ('rule', 'manual') AND sc.kind = 'savings' FROM transactions m "
        "JOIN transactions s ON s.id = m.mirror_of JOIN accounts ma ON ma.id = m.account_id "
        "JOIN accounts sa ON sa.id = s.account_id LEFT JOIN manual_overrides o ON o.tx_key = m.tx_key "
        "LEFT JOIN categories sc ON sc.id = s.category_id").fetchall()
    undone = 0
    for mirror_id, mirror_kind, source_kind, label_norm, decision, saved in rows:
        if mirror_kind == "savings" and source_kind != "savings" and (saved or _may_be_transfer(label_norm)):
            continue
        conn.execute("UPDATE transactions SET mirror_of = NULL, category_id = ?, manual = ?, classified_by = ? "
                     "WHERE id = ?", (decision, int(decision is not None),
                                      None if decision is None else "manual", mirror_id))
        undone += 1
    return undone


def pair_internal_transfers(conn: sqlite3.Connection) -> int:
    """Apparie les virements internes ; renvoie le nombre de paires créées.

    La jambe côté compte `savings` reçoit `mirror_of` = id de l'autre jambe et sa catégorie ; elle perd son
    indicateur `manual` (sa décision reste dans `manual_overrides`) : c'est la source qui porte la décision.

    Les meilleures paires d'abord, toutes dates confondues : écart le plus court, puis plus petits ids. Une source
    qu'une règle ou l'utilisateur a classée hors épargne, ou un prélèvement classé en épargne, ne sert qu'à défaut
    d'une autre.
    """
    rows = conn.execute(
        "SELECT t.id, a.kind, t.op_date, t.amount_cents, t.label_norm, "
        "CASE WHEN t.classified_by IN ('rule', 'manual') THEN c.kind = 'savings' END FROM transactions t "
        "JOIN accounts a ON a.id = t.account_id LEFT JOIN sections s ON s.id = t.section_id "
        "LEFT JOIN categories c ON c.id = t.category_id "
        "WHERE t.mirror_of IS NULL AND t.amount_cents != 0 AND (s.id IS NULL OR s.status = 'ok') "
        "AND t.id NOT IN (SELECT mirror_of FROM transactions WHERE mirror_of IS NOT NULL)").fetchall()
    sources: dict[int, list[tuple]] = {}              # montant -> jambes hors livret
    for tx_id, kind, op_date, amount, label_norm, saved in rows:         # saved : None sans classement explicite
        transfer = _may_be_transfer(label_norm)
        if kind != "savings" and (transfer or saved):
            sources.setdefault(amount, []).append((tx_id, op_date, saved == 0 or not transfer))
    candidates = []                                   # (à défaut d'une autre, écart en jours, source, miroir)
    for mirror_id, kind, op_date, amount, *_ in rows:
        if kind != "savings" or -amount not in sources:
            continue
        day = date.fromisoformat(op_date)
        for source_id, source_date, fallback in sources[-amount]:
            gap = abs((date.fromisoformat(source_date) - day).days)
            if gap <= MAX_GAP_DAYS:
                candidates.append((fallback, gap, source_id, mirror_id))
    used: set[int] = set()
    pairs = 0
    for _, _, source_id, mirror_id in sorted(candidates):
        if source_id in used or mirror_id in used:
            continue
        conn.execute(
            "UPDATE transactions SET mirror_of = ?, rule_id = NULL, manual = 0, "
            "category_id = (SELECT category_id FROM transactions WHERE id = ?), "
            "classified_by = CASE WHEN (SELECT category_id FROM transactions WHERE id = ?) IS NULL "
            "THEN NULL ELSE 'pair' END WHERE id = ?",
            (source_id, source_id, source_id, mirror_id))
        used.update((source_id, mirror_id))
        pairs += 1
    return pairs


def classify_paired_sources(conn: sqlite3.Connection) -> int:
    """Classe en Épargne / <livret> les jambes sources appariées non manuelles et sans règle : sans catégorie,
    classées par le modèle (appariement > modèle) ou déjà par appariement (catégorie recalculée, par exemple après
    un changement de correspondance compte → sous-catégorie).

    Une source classée par règle garde sa catégorie ; seules les jambes miroir portées par un compte d'épargne
    sont concernées. N'écrit que les sources dont l'état change ; renvoie leur nombre.
    """
    rows = conn.execute(
        "SELECT t.id, m.account_id FROM transactions t JOIN transactions m ON m.mirror_of = t.id "
        "JOIN accounts a ON a.id = m.account_id "
        "WHERE (t.category_id IS NULL OR t.classified_by IN ('model', 'pair')) AND t.manual = 0 "
        "AND a.kind = 'savings' ORDER BY t.id").fetchall()
    cache: dict[int, int] = {}
    changed = []
    for tx_id, account_id in rows:
        if account_id not in cache:
            cache[account_id] = savings_category_for_account(conn, account_id)
        cur = conn.execute(
            "UPDATE transactions SET category_id = ?1, rule_id = NULL, classified_by = 'pair', confidence = NULL, "
            "suggested_category_id = NULL, suggestion_reason = NULL, suggestion_support = NULL WHERE id = ?2 "
            "AND (category_id IS NOT ?1 OR rule_id IS NOT NULL OR classified_by IS NOT 'pair' "
            "OR confidence IS NOT NULL OR suggested_category_id IS NOT NULL OR suggestion_reason IS NOT NULL "
            "OR suggestion_support IS NOT NULL)", (cache[account_id], tx_id))
        if cur.rowcount:
            changed.append(tx_id)
    sync_mirrors(conn, changed)
    return len(changed)
