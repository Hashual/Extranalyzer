"""Onglet « Bilan annuel » : rétrospective d'une année (totaux comparés aux mêmes dates de l'année précédente, podium
des catégories, faits marquants, mois). Calculs dans `app.analytics.yearly` ; montants en euros dans le JSON."""
import sqlite3
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.analytics import yearly
from app.deps import get_conn
from app.importer.amounts import from_cents
from app.tabs._params import _accounts
from app.tabs.registry import Tab
from app.web_json import to_jsonable

router = APIRouter()

# Clés dont la valeur est en centimes (converties en euros dans le JSON).
_CENTS = {"expenses", "income", "savings", "unclassified_debits", "unclassified_credits", "per_day", "amount",
          "previous", "paid", "per_month", "yearly"}
# « recurring » : le fait marquant (un objet) et, dans le jour le plus cher, la part récurrente (des centimes).
_CENTS_OR_OBJECT = _CENTS | {"recurring"}


def _euros(node, key=None):
    if isinstance(node, dict):
        return {k: _euros(v, k) for k, v in node.items()}
    if isinstance(node, list):
        return [_euros(v) for v in node]
    return from_cents(node) if key in _CENTS_OR_OBJECT and isinstance(node, int) else node


def _today() -> date:
    return date.today()


@router.get("/summary")
def summary(conn: Annotated[sqlite3.Connection, Depends(get_conn)],
            year: Annotated[int | None, Query(ge=yearly.MIN_YEAR, le=yearly.MAX_YEAR)] = None,
            accounts: str | None = Query(None)):
    return to_jsonable(_euros(yearly.review(conn, year, _accounts(accounts), _today())))


TAB = Tab("bilan", "Bilan annuel", 18, router, group="suivi")
