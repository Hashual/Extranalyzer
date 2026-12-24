"""Onglet « Abonnements » : prélèvements réguliers (abonnements et charges fixes), échéances des 30 prochains jours et
alertes. Calculs dans `app.analytics.subscriptions` ; montants en euros dans le JSON. La période de la barre commune
est ignorée : l'analyse porte toujours sur les 24 mois avant aujourd'hui."""
import sqlite3
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.analytics import subscriptions
from app.deps import get_conn
from app.importer.amounts import from_cents
from app.tabs._params import _accounts
from app.tabs.registry import Tab
from app.web_json import to_jsonable

router = APIRouter()

# Clés dont la valeur est en centimes (converties en euros dans le JSON).
_CENTS = {"amount", "last_amount", "old_amount", "new_amount", "usual_amount", "extra_yearly", "excess", "monthly",
          "yearly", "total", "month_total"}


def _euros(node, key=None):
    if isinstance(node, dict):
        return {k: _euros(v, k) for k, v in node.items()}
    if isinstance(node, list):
        return [_euros(v) for v in node]
    return from_cents(node) if key in _CENTS and isinstance(node, int) else node


def _today() -> date:
    return date.today()


@router.get("/summary")
def summary(conn: Annotated[sqlite3.Connection, Depends(get_conn)], accounts: str | None = Query(None)):
    return to_jsonable(_euros(subscriptions.summary(conn, _accounts(accounts), _today())))


TAB = Tab("abonnements", "Abonnements", 16, router, group="suivi")
