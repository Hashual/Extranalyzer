"""Onglet « Vue d'ensemble » : totaux, répartition, évolution mensuelle, hausses et récurrents."""
import sqlite3
from dataclasses import asdict
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends

from app.analytics.periods import Period, previous_period
from app.analytics.recurring import recurring
from app.analytics.totals import by_category, monthly_series, top_increases, totals
from app.deps import get_conn
from app.tabs._params import Scope, scope
from app.tabs.registry import Tab
from app.web_json import to_jsonable

router = APIRouter()

TREND_MONTHS = 12


def _data_range(conn: sqlite3.Connection) -> Period | None:
    low, high = conn.execute("SELECT MIN(op_date), MAX(op_date) FROM transactions").fetchone()
    return None if low is None else Period(date.fromisoformat(low), date.fromisoformat(high))


def _trend_period(p: Period, data: Period) -> Period:
    """Au moins les douze mois qui finissent avec la période (un mois seul ne montre aucune évolution), sans remonter
    avant le premier mois de données."""
    months = p.end.year * 12 + p.end.month - TREND_MONTHS      # mois calendaire, compté depuis l'an 0
    year = date(max(months // 12, 1), months % 12 + 1, 1)
    return Period(min(max(min(p.start, year), data.start.replace(day=1)), p.end), p.end)


@router.get("/summary")
def summary(conn: Annotated[sqlite3.Connection, Depends(get_conn)], s: Annotated[Scope, Depends(scope)]):
    p, accounts = s.period, s.account_ids
    reference = s.compare or previous_period(p)     # les hausses se mesurent toujours par rapport à une période
    data = _data_range(conn)
    return to_jsonable({
        "totals": asdict(totals(conn, p, accounts)),
        "compare_totals": None if s.compare is None else asdict(totals(conn, s.compare, accounts)),
        "by_category": [{"id": cid, "name": name, "amount": amount}
                        for cid, name, amount in by_category(conn, p, accounts, "expense", "parent")],
        "monthly": monthly_series(conn, p, accounts),
        "trend": [] if data is None else monthly_series(conn, _trend_period(p, data), accounts),
        # Dépenses de toutes les données, par ordre décroissant : la couleur d'une catégorie en dépend, et ne change
        # donc pas d'une période à l'autre.
        "category_rank": [] if data is None else
                         [name for cid, name, _ in by_category(conn, data, accounts, "expense", "parent")
                          if cid is not None],
        "data_from": None if data is None else data.start,
        "top_increases": [{"name": name, "increase": delta}
                          for name, delta in top_increases(conn, p, reference, accounts)],
        "recurring": recurring(conn, p, accounts),
    })


TAB = Tab("overview", "Vue d'ensemble", 10, router)
