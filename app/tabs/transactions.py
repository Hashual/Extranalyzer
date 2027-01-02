"""Onglet « Transactions » : tableau filtrable, triable, paginé, avec reclassement manuel et export CSV."""
import csv
import io
import re
import sqlite3
import unicodedata
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from app.deps import get_conn
from app.importer.amounts import from_cents
from app.tabs._params import Scope, scope
from app.tabs._transactions import (ROW_FROM, ROW_SELECT, MonthBody, ReclassBody, listed_clause, row_to_dict,
                                    set_category, set_month)
from app.tabs.registry import Tab
from app.web_json import to_jsonable

PAGE_SIZE = 50
ORDER_BY = {
    "date_desc": "t.op_date DESC, t.id DESC",
    "date_asc": "t.op_date ASC, t.id ASC",
    "amount_asc": "t.amount_cents ASC, t.op_date DESC, t.id DESC",
    "amount_desc": "t.amount_cents DESC, t.op_date DESC, t.id DESC",
}

Sort = Literal["date_desc", "date_asc", "amount_asc", "amount_desc"]
CSV_HEADER = ["Date", "Libellé", "Montant", "Compte", "Catégorie", "Sous-catégorie", "Classement", "Compté en"]
CLASSIFIED = {"manual": "manuel", "rule": "règle", "model": "suggestion automatique", "pair": "virement interne"}

router = APIRouter()
Conn = Annotated[sqlite3.Connection, Depends(get_conn)]

_AMOUNT = re.compile(r"[+-]?(\d{1,7})(?:[.,](\d{1,2}))?\s*€?")


def _fold(text: str) -> str:
    """Minuscules sans accents : « epicerie » trouve « Épicerie »."""
    return "".join(c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c))


def _search_filter(conn: sqlite3.Connection, q: str) -> tuple[str, list]:
    """Texte cherché dans le libellé ; un nombre cherche aussi le montant, sans tenir compte du signe
    (« 42,90 » : exactement 42,90 € ; « 42 » : de 42,00 € à 42,99 €)."""
    q = q.strip()
    if not q:
        return "", []
    conn.create_function("fold", 1, _fold, deterministic=True)
    clause, params = "instr(fold(t.label), ?) > 0", [_fold(q)]
    if number := _AMOUNT.fullmatch(q):
        euros, decimals = int(number[1]) * 100, number[2]
        low = euros + int((decimals or "0").ljust(2, "0"))
        clause = f"({clause} OR abs(t.amount_cents) BETWEEN ? AND ?)"
        params += [low, low if decimals else euros + 99]
    return f" AND {clause}", params


def _category_filter(raw: str | None) -> tuple[str, list]:
    if raw is None or raw == "":
        return "", []
    if raw == "none":
        return " AND t.category_id IS NULL", []
    if not (raw.isascii() and raw.isdigit() and len(raw) <= 18):     # « ² » est un chiffre pour isdigit, pas pour int
        raise HTTPException(422, "category : identifiant ou « none » attendu")
    cid = int(raw)       # une racine inclut ses sous-catégories
    return " AND (t.category_id = ? OR c.parent_id = ?)", [cid, cid]


def _filters(conn: Conn, s: Annotated[Scope, Depends(scope)], q: Annotated[str, Query(max_length=200)] = "",
             category: str | None = None) -> tuple[str, list]:
    """Clause WHERE commune à la liste et à l'export."""
    where, params = listed_clause(s.period, s.account_ids, include_mirrors=True)
    for clause, extra in (_category_filter(category), _search_filter(conn, q)):
        where += clause
        params += extra
    return where, params


Filters = Annotated[tuple[str, list], Depends(_filters)]


@router.get("/list")
def list_transactions(conn: Conn, filters: Filters, s: Annotated[Scope, Depends(scope)], sort: Sort = "date_desc",
                      page: Annotated[int, Query(ge=1, le=1_000_000)] = 1):
    where, params = filters
    # Les natures réunies dans chaque somme : l'interface la masque si l'une d'elles l'est.
    # Une opération comptée dans un autre mois est listée à sa date, mais n'entre pas dans les sommes.
    total, elsewhere, debits, credits, debit_kinds, credit_kinds = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(NOT counted), 0), COALESCE(SUM(MIN(cents, 0)) FILTER (WHERE counted), 0), "
        "COALESCE(SUM(MAX(cents, 0)) FILTER (WHERE counted), 0), "
        "GROUP_CONCAT(DISTINCT CASE WHEN counted AND cents < 0 THEN COALESCE(kind, 'expense') END), "
        "GROUP_CONCAT(DISTINCT CASE WHEN counted AND cents > 0 THEN COALESCE(kind, 'income') END) "
        "FROM (SELECT t.amount_cents AS cents, c.kind AS kind, t.budget_date BETWEEN ? AND ? AS counted "
        f"{ROW_FROM} WHERE {where})", [s.period.start.isoformat(), s.period.end.isoformat(), *params]).fetchone()
    pages = max(1, -(-total // PAGE_SIZE))
    page = min(page, pages)          # la liste a pu raccourcir depuis : autre période, opération reclassée
    rows = conn.execute(f"{ROW_SELECT} WHERE {where} ORDER BY {ORDER_BY[sort]} LIMIT ? OFFSET ?",
                        params + [PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()
    return to_jsonable({"items": [row_to_dict(r, s.period) for r in rows], "total": total, "elsewhere": elsewhere, "page": page,
                        "pages": pages,
                        "debits": from_cents(debits), "credits": from_cents(credits),
                        "debit_kinds": sorted(debit_kinds.split(",")) if debit_kinds else [],
                        "credit_kinds": sorted(credit_kinds.split(",")) if credit_kinds else []})


def _csv_text(value: str | None) -> str:
    """Texte sans danger pour un tableur : un libellé qui commence comme une formule est précédé d'une apostrophe."""
    text = value or ""
    return f"'{text}" if text[:1] in "=+-@\t\r" and text else text


@router.get("/export.csv")
def export_csv(conn: Conn, filters: Filters, s: Annotated[Scope, Depends(scope)], sort: Sort = "date_desc"):
    """Toutes les opérations de la liste filtrée (sans pagination), au format attendu par un tableur en français :
    point-virgule, virgule décimale, UTF-8 avec marque d'ordre."""
    where, params = filters
    rows = conn.execute(f"""
        SELECT t.op_date, t.label, t.amount_cents, a.label, a.number, COALESCE(p.name, c.name),
               CASE WHEN p.id IS NOT NULL THEN c.name END, t.classified_by, substr(t.budget_date, 1, 7)
        {ROW_FROM} LEFT JOIN categories p ON p.id = c.parent_id
        WHERE {where} ORDER BY {ORDER_BY[sort]}""", params)
    out = io.StringIO()
    writer = csv.writer(out, delimiter=";")
    writer.writerow(CSV_HEADER)
    for day, label, cents, account, number, category, child, by, month in rows:
        writer.writerow([day, _csv_text(label), str(from_cents(cents)).replace(".", ","),
                         _csv_text(f"{account} ••{number[-4:]}"), _csv_text(category or "À classer"), _csv_text(child),
                         CLASSIFIED.get(by, ""), month])
    name = f"extranalyzer_{s.period.start}_{s.period.end}.csv"
    return Response("\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.post("/{tx_id}/category")
def post_category(tx_id: int, body: ReclassBody, conn: Conn):
    return to_jsonable(set_category(conn, tx_id, body.category_id))


@router.post("/{tx_id}/month")
def post_month(tx_id: int, body: MonthBody, conn: Conn):
    return to_jsonable(set_month(conn, tx_id, body.month))


TAB = Tab("transactions", "Transactions", 30, router, group="operations")
