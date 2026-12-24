"""Onglet « Analyses » : flux d'argent, rythme du mois, calendrier des dépenses, jours de la semaine, répartition
détaillée et taux d'épargne. Calculs dans `app.analytics.flows` ; montants en euros dans le JSON."""
import sqlite3
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends

from app.analytics import flows
from app.deps import get_conn
from app.importer.amounts import from_cents
from app.tabs._params import Scope, scope
from app.tabs.registry import Tab
from app.web_json import to_jsonable

router = APIRouter()

# Clés dont la valeur (ou chaque élément de la liste) est en centimes, convertie en euros dans le JSON.
_CENTS = {"amount", "amounts", "total", "spent", "usual", "projection", "current", "previous", "average", "income",
          "savings"}


def _euros(node, key=None):
    if isinstance(node, dict):
        return {k: _euros(v, k) for k, v in node.items()}
    if isinstance(node, list):
        return [_euros(v, key) for v in node]
    return from_cents(node) if key in _CENTS and node is not None else node


def _today() -> date:
    return date.today()


@router.get("/summary")
def summary(conn: Annotated[sqlite3.Connection, Depends(get_conn)], s: Annotated[Scope, Depends(scope)]):
    return to_jsonable(_euros(flows.summary(conn, s.period, s.account_ids, _today())))


TAB = Tab("analyses", "Analyses", 12, router, group="suivi")
