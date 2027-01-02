"""Lignes de transaction renvoyées par les onglets, reclassement manuel et mois de prise en compte (partagés par les
onglets Transactions et Catégories, pour que chacun reste utilisable seul)."""
import sqlite3

from fastapi import HTTPException
from pydantic import BaseModel

from app.analytics.periods import Period
from app.analytics.totals import scope_clause
from app.classify.rules import set_manual_category
from app.importer.amounts import from_cents
from app.store.repo import set_counted_month

ROW_FROM = """
    FROM transactions t
    JOIN accounts a ON a.id = t.account_id
    LEFT JOIN categories c ON c.id = t.category_id
"""
ROW_SELECT = """
    SELECT t.id, t.op_date, t.label, t.amount_cents, t.account_id, t.category_id, c.name, t.manual,
           t.mirror_of, t.classified_by, t.confidence, t.suggestion_reason, t.moved_to,
           (SELECT r.id FROM receipts r WHERE r.tx_key = t.tx_key AND r.link_broken = 0 AND r.status = 'ok') AS receipt_id
""" + ROW_FROM


class ReclassBody(BaseModel):
    category_id: int | None


class MonthBody(BaseModel):
    month: str | None                   # « AAAA-MM » ; null : le mois de la date


def listed_clause(p: Period, account_ids: list[int] | None, include_mirrors: bool = False) -> tuple[str, list]:
    """`scope_clause` d'une liste : les opérations comptées dans la période et, pour qu'on les retrouve à leur date, celles
    de la période que l'utilisateur compte dans un autre mois (`elsewhere` ; à exclure des sommes)."""
    counted, params = scope_clause(p, account_ids, include_mirrors)
    dated, dated_params = scope_clause(p, account_ids, include_mirrors, real_dates=True)
    return f"(({counted}) OR (t.moved_to IS NOT NULL AND {dated}))", params + dated_params


def row_to_dict(row: tuple, listed: Period | None = None) -> dict:
    """Ligne de l'API. `counted_month` : mois choisi par l'utilisateur, None si c'est celui de la date ; `elsewhere` :
    il est hors de la période `listed`."""
    (tx_id, op_date, label, cents, account_id, category_id, category_name, manual, mirror_of,
     classified_by, confidence, suggestion_reason, moved_to, receipt_id) = row
    return {"id": tx_id, "op_date": op_date, "label": label, "amount": from_cents(cents),
            "account_id": account_id, "category_id": category_id, "category_name": category_name,
            "manual": bool(manual), "mirror": mirror_of is not None,
            "classified_by": classified_by, "confidence": confidence, "suggestion_reason": suggestion_reason,
            "receipt_id": receipt_id, "counted_month": moved_to and moved_to[:7],
            "elsewhere": bool(moved_to and listed
                              and not listed.start.isoformat() <= moved_to <= listed.end.isoformat())}


def _exists(conn: sqlite3.Connection, tx_id: int) -> None:
    if conn.execute("SELECT 1 FROM transactions WHERE id = ?", (tx_id,)).fetchone() is None:
        raise HTTPException(404, f"transaction {tx_id} introuvable")


def _row(conn: sqlite3.Connection, tx_id: int) -> dict:
    return row_to_dict(conn.execute(ROW_SELECT + " WHERE t.id = ?", (tx_id,)).fetchone())


def set_month(conn: sqlite3.Connection, tx_id: int, month: str | None) -> dict:
    """Compte l'opération dans `month` (None : le mois de sa date) ; renvoie la ligne mise à jour."""
    _exists(conn, tx_id)
    try:
        with conn:
            set_counted_month(conn, tx_id, month)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return _row(conn, tx_id)


def set_category(conn: sqlite3.Connection, tx_id: int, category_id: int | None) -> dict:
    """Classement manuel (None : retour aux règles) ; renvoie la ligne mise à jour."""
    _exists(conn, tx_id)
    if category_id is not None and \
            conn.execute("SELECT 1 FROM categories WHERE id = ?", (category_id,)).fetchone() is None:
        raise HTTPException(404, f"catégorie {category_id} introuvable")
    try:
        set_manual_category(conn, tx_id, category_id)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return _row(conn, tx_id)
