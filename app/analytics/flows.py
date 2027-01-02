"""Analyses visuelles d'une période : flux d'argent, rythme du mois, calendrier des dépenses, jours de la semaine,
répartition détaillée et taux d'épargne. Tout est en centimes entiers (sauf les taux) et rien n'est écrit en base.

« Dépense » a partout le sens de la Vue d'ensemble : opérations de nature `expense` (remboursements déduits) et
débits à classer. Les crédits à classer ne sont pas des revenus.

Les analyses dans le temps se limitent à la période *couverte* : de la première opération au plus tôt, à aujourd'hui ou
à la fin du mois de la dernière opération au plus tard (un relevé importé couvre son mois) ; dans le mois en cours, au
dernier jour connu si les données ont du retard. Une période de l'an 1 à l'an 9999 ne coûte donc pas plus cher que les
données elles-mêmes, et un jour inconnu n'est pas un jour à 0 €.
"""
import calendar
import json
import sqlite3
from collections import defaultdict
from datetime import date, timedelta

from app.analytics.coverage import STALE_DAYS, last_covered
from app.analytics.periods import Period, month_keys
from app.analytics.recurring import recurring
from app.analytics.totals import (ANALYSIS_FROM, EFFECTIVE_KIND, SIGNED_AMOUNT, UNCLASSIFIED, category_rank,
                                  scope_clause)

TOP_CATEGORIES = 7                  # catégories de dépense nommées dans le flux ; le reste devient « Autres »
TOP_SOURCES = 7                     # sources de revenu affichées, « Autres entrées » comprise
# Couleurs --chart-n des catégories, dans l'ordre de category_rank ; la première (bleue) reste à l'épargne, comme dans
# app/web/charts.js (CATEGORY_COLORS).
CATEGORY_SLOTS = (2, 3, 4, 5, 6, 7, 8)
HISTORY_MONTHS = 6                  # mois moyennés pour le rythme habituel
EDGE_DAYS = 7                       # premier mois de données : complet s'il commence avant le 8
CALENDAR_MONTHS = 12
MONTH_DAYS = 31                     # au plus : calendrier mensuel ; au-delà, carte de chaleur par semaines
HEAT_LEVELS = 5
HABIT_MONTHS = 24                   # jours de la semaine : au plus les deux dernières années (habitudes actuelles)
RECURRING_MONTHS = 12               # dépenses à échéance : reconnues sur un an avant et un an après la période
RATE_MONTHS = 60                    # mois affichés au plus dans le taux d'épargne
RATE_TARGET = 0.2                   # repère usuel d'épargne

_DATE_INDEX = "idx_transactions_budget_date"
_EMPTY_FLOW = {"sources": [], "targets": [], "total": 0}

# Nature d'une opération : son `kind` effectif ou, à classer, 'debit' ou 'credit' selon son signe.
_NATURE = f"COALESCE({EFFECTIVE_KIND}, CASE WHEN t.amount_cents < 0 THEN 'debit' ELSE 'credit' END)"
_SPENDING = ("expense", "debit")


# --- Données ------------------------------------------------------------------------------------

def _month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def _shift_month(d: date, n: int) -> date:
    """Premier jour du mois situé `n` mois après celui de `d` (borné à l'an 1)."""
    index = max(d.year * 12 + d.month - 1 + n, 12)
    return date(index // 12, index % 12 + 1, 1)


def _month_key(d: date) -> str:
    return d.isoformat()[:7]


def _analysis_from(p: Period) -> str:
    """ANALYSIS_FROM, lu par l'index des dates si la période est courte, en entier sinon : sans statistiques, SQLite se
    trompe d'index ou relit dix ans d'opérations pour un mois, et l'index ralentit une lecture presque complète."""
    how = "NOT INDEXED" if (p.end - p.start).days > 3 * 366 else f"INDEXED BY {_DATE_INDEX}"
    return ANALYSIS_FROM.replace("transactions t", f"transactions t {how}", 1)


def _bounds(conn: sqlite3.Connection, account_ids: list[int] | None, real_dates: bool) -> tuple[date, date] | None:
    """Première et dernière opération des comptes choisis : dates des relevés (jusqu'où les données sont connues) ou
    jours où elles sont comptées."""
    where, params = scope_clause(Period(date.min, date.max), account_ids, real_dates=real_dates)
    day = "op_date" if real_dates else "budget_date"
    found = [conn.execute(f"""SELECT t.{day} FROM transactions t INDEXED BY idx_transactions_{day}
                              JOIN accounts a ON a.id = t.account_id
                              WHERE {where} ORDER BY t.{day} {order} LIMIT 1""", params).fetchone()
             for order in ("ASC", "DESC")]
    return None if found[0] is None else (date.fromisoformat(found[0][0]), date.fromisoformat(found[1][0]))


class _Operations:
    """Opérations d'une période agrégées par jour, nature et catégorie : une seule lecture sert toutes les cartes.

    Avant `daily_from` (premier jour d'un mois), aucune carte n'a besoin du jour : les opérations sont agrégées par
    mois, au jour de la première, ce qui divise par cinq les lignes lues sur dix ans."""

    def __init__(self, conn: sqlite3.Connection, p: Period, account_ids: list[int] | None, daily_from: date):
        where, params = scope_clause(p, account_ids)
        # (jour ISO, nature, id de catégorie ou None, somme brute, somme vue de l'épargne)
        self.rows: list[tuple] = []
        self.spent: dict[str, int] = defaultdict(int)          # dépense nette du jour
        self.count: dict[str, int] = defaultdict(int)          # opérations de dépense du jour
        for *row, count in conn.execute(
                f"""SELECT MIN(t.budget_date), {_NATURE}, t.category_id, SUM(t.amount_cents),
                           SUM({SIGNED_AMOUNT['savings']}), COUNT(*)
                    {_analysis_from(p)} WHERE {where}
                    GROUP BY CASE WHEN t.budget_date >= ? THEN t.budget_date ELSE substr(t.budget_date, 1, 7) END, 2, 3""",
                [*params, daily_from.isoformat()]):
            self.rows.append(row)
            day, nature, _, amount, _ = row
            if nature in _SPENDING:
                self.spent[day] -= amount
                self.count[day] += count
        self.months = {day[:7] for day, *_ in self.rows}

    def by_category(self, p: Period) -> dict[tuple[str, int | None], int]:
        """Montant net par (nature, catégorie) sur `p`, positif dans le sens de la nature (une dépense est positive)."""
        start, end, nets = p.start.isoformat(), p.end.isoformat(), defaultdict(int)
        for day, nature, cid, amount, saved in self.rows:
            if start <= day <= end:
                nets[nature, cid] += -amount if nature in _SPENDING else saved if nature == "savings" else amount
        return nets

    def by_month(self, p: Period) -> dict[str, list[int]]:
        """[revenus, épargne nette] de chaque mois de `p`."""
        start, end, months = p.start.isoformat(), p.end.isoformat(), {k: [0, 0] for k in month_keys(p)}
        for day, nature, _, amount, saved in self.rows:
            if start <= day <= end:
                if nature == "income":
                    months[day[:7]][0] += amount
                elif nature == "savings":
                    months[day[:7]][1] += saved
        return months

    def cumulated(self, first: date, last: date) -> list[int]:
        """Dépense cumulée au soir de chaque jour, de `first` à `last` inclus."""
        total, values = 0, []
        for i in range((last - first).days + 1):
            total += self.spent.get((first + timedelta(days=i)).isoformat(), 0)
            values.append(total)
        return values


# --- Où va l'argent, et répartition détaillée ------------------------------------------------------

class _Categories:
    """Arbre des catégories : nom, racine, et couleur des racines les plus dépensées de l'historique."""

    def __init__(self, conn: sqlite3.Connection, data: Period, account_ids: list[int] | None):
        rows = conn.execute("SELECT id, name, parent_id FROM categories").fetchall()
        self.name = {cid: name for cid, name, *_ in rows}
        self.root = {cid: cid if parent is None else parent for cid, _, parent in rows}
        self.slot = {cid: slot for (cid, _), slot in zip(category_rank(conn, data, account_ids), CATEGORY_SLOTS)}


def _breakdown(nets: dict, categories: _Categories) -> list[dict]:
    """Dépenses nettes par racine puis sous-catégorie, de la plus grosse à la plus petite (négatives à la fin)."""
    roots: dict[int | None, dict] = {}
    for (nature, cid), cents in nets.items():
        if nature not in _SPENDING or not cents:
            continue
        root_id = categories.root.get(cid)
        root = roots.setdefault(root_id, {"id": root_id, "name": categories.name.get(root_id, UNCLASSIFIED),
                                          "amount": 0, "slot": categories.slot.get(root_id), "children": []})
        root["amount"] += cents
        root["children"].append({"id": cid, "name": "Sans sous-catégorie" if cid == root_id else categories.name[cid],
                                 "amount": cents})
    result = sorted(roots.values(), key=lambda r: (-r["amount"], r["name"]))
    for root in result:
        root["children"].sort(key=lambda c: (-c["amount"], c["name"]))
        if [c["id"] for c in root["children"]] == [root["id"]]:
            root["children"] = []                           # tout est à la racine : rien à détailler
    return result


def _item(role: str, kind: str, name: str, amount: int, cid: int | None = None, slot: int | None = None) -> dict:
    return {"role": role, "kind": kind, "id": cid, "name": name, "amount": amount, "slot": slot}


def _grouped(items: list[dict], limit: int, name: str) -> list[dict]:
    """Les `limit` plus gros éléments, puis un seul « Autres » (jamais pour cacher un élément unique)."""
    items = sorted(items, key=lambda i: (-i["amount"], i["name"]))
    if len(items) <= limit + 1:
        return items
    rest = items[limit:]
    return [*items[:limit], {**_item("others", rest[0]["kind"], name, sum(i["amount"] for i in rest)),
                             "members": [i["name"] for i in rest]}]


def _flow(nets: dict, categories: _Categories, breakdown: list[dict]) -> dict:
    """Sources et destinations de l'argent, de même total au centime. Un poste au net négatif change de côté."""
    detailed = {categories.root[cid] for nature, cid in nets if nature == "income" and categories.root[cid] != cid}
    income, payback, saved, credits = [], [], 0, 0
    for (nature, cid), cents in nets.items():
        if nature == "income" and cents:
            name = categories.name[cid] + (" (sans sous-catégorie)" if cid in detailed else "")
            side, role = (income, "income") if cents > 0 else (payback, "payback")
            side.append(_item(role, "income", name, abs(cents), cid))
        elif nature == "savings":
            saved += cents
        elif nature == "credit":
            credits += cents
    roots = [r for r in breakdown if r["id"] is not None]
    refunds = [_item("refund", "expense", r["name"], -r["amount"], r["id"]) for r in roots if r["amount"] < 0]
    spent = [_item("category", "expense", r["name"], r["amount"], r["id"], r["slot"]) for r in roots
             if r["amount"] > 0]
    unclassified = sum(r["amount"] for r in breakdown if r["id"] is None)

    sources = _grouped(income, TOP_SOURCES - 1, "Autres entrées")
    if credits:
        sources.append(_item("unclassified", "income", "Crédits à classer", credits))
    sources += _grouped(refunds, 2, "Autres remboursements")
    if saved < 0:
        sources.append(_item("savings", "savings", "Retraits d'épargne", -saved))
    # Une catégorie peut déjà s'appeler « Autres » : deux lignes du même nom se confondraient.
    targets = _grouped(spent, TOP_CATEGORIES,
                       "Autres catégories" if any(i["name"] == "Autres" for i in spent) else "Autres")
    if unclassified:
        targets.append(_item("unclassified", "expense", UNCLASSIFIED, unclassified))
    targets += _grouped(payback, 2, "Autres sommes rendues")
    if saved > 0:
        targets.append(_item("savings", "savings", "Épargne", saved))
    gap = sum(i["amount"] for i in sources) - sum(i["amount"] for i in targets)
    if gap > 0:
        targets.append(_item("balance", "balance", "Reste", gap))
    elif gap < 0:
        sources.append(_item("balance", "balance", "Puisé dans le solde", -gap))
    return {"sources": sources, "targets": targets, "total": sum(i["amount"] for i in sources)}


# --- Rythme du mois ----------------------------------------------------------------------------------

def _paid_before(conn: sqlite3.Connection, month: Period, account_ids: list[int] | None) -> int:
    """Dépenses de `month` déjà payées un autre mois (loyer viré la veille du 1er)."""
    where, params = scope_clause(month, account_ids)
    return conn.execute(f"SELECT COALESCE(-SUM(t.amount_cents), 0) {ANALYSIS_FROM} WHERE {where} "
                        f"AND t.moved_to IS NOT NULL AND {_NATURE} IN ('expense', 'debit')", params).fetchone()[0]


def _rhythm(ops: _Operations, first: date, last: date, as_of: date, in_progress: bool, paid_before: int) -> dict:
    """Dépense cumulée du mois de `as_of`, face au mois précédent et à la moyenne des mois d'avant.

    La fin d'un mois court se compare à la fin des mois longs : au dernier jour, la moyenne est celle des totaux.
    Seuls comptent les mois connus : ni un mois sans aucune opération (relevé manquant), ni un premier mois entamé."""
    month = as_of.replace(day=1)
    size = _month_end(month).day
    current = ops.cumulated(month, as_of)
    starts = [_shift_month(month, -i) for i in range(HISTORY_MONTHS, 0, -1)]
    history = {m: ops.cumulated(m, _month_end(m)) for m in sorted(set(starts))
               if m < month and first <= m + timedelta(days=EDGE_DAYS) and _month_key(m) in ops.months}
    average = usual = projection = None
    if history:
        average = [round(sum(c[-1] if day == size else c[min(day, len(c)) - 1] for c in history.values())
                         / len(history)) for day in range(1, size + 1)]
        usual = average[as_of.day - 1]
        if in_progress and as_of.day < size:
            left = average[-1] - usual                  # … moins ce qui n'est plus attendu, car payé un autre mois
            projection = current[-1] + (min(left, max(average[-1] - paid_before, 0)) if paid_before > 0 else left)
    previous = _shift_month(month, -1)
    return {"month": _month_key(month), "as_of": as_of, "in_progress": in_progress,
            "previous_month": _month_key(previous), "history_months": [_month_key(m) for m in history],
            "last_operation": min(last, as_of),
            "spent": current[-1], "usual": usual, "projection": projection,
            "current": current, "previous": history.get(previous), "average": average}


# --- Calendrier et jours de la semaine -----------------------------------------------------------------

def _heat_levels(amounts: list[int | None]) -> list[int]:
    """Palier 1 à 5 de chaque jour de dépense, par quantiles des jours de dépense (0 : rien, remboursé ou inconnu)."""
    positive = sorted(a for a in amounts if a and a > 0)
    cuts = [positive[len(positive) * k // HEAT_LEVELS] for k in range(1, HEAT_LEVELS)] if positive else []
    return [1 + sum(a >= cut for cut in cuts) if a and a > 0 else 0 for a in amounts]


def _calendar(ops: _Operations, p: Period, covered: Period) -> dict:
    """Dépense de chaque jour : tout le mois demandé (jours inconnus à None), ou les 12 derniers mois couverts."""
    if (p.end - p.start).days < MONTH_DAYS:
        mode, shown = "month", p
    else:
        mode = "year"
        shown = Period(max(covered.start, _shift_month(covered.end, 1 - CALENDAR_MONTHS)), covered.end)
    dates = [shown.start + timedelta(days=i) for i in range((shown.end - shown.start).days + 1)]
    amounts = [ops.spent.get(d.isoformat(), 0) if covered.start <= d <= covered.end else None for d in dates]
    return {"mode": mode, "start": shown.start, "end": shown.end, "amounts": amounts,
            "counts": [0 if a is None else ops.count.get(d.isoformat(), 0)
                       for d, a in zip(dates, amounts, strict=True)],
            "levels": _heat_levels(amounts)}


def _regular(months: list[int]) -> bool:
    """Vrai si trois mois sur quatre au moins ressemblent (±10 %) au mois d'avant ou d'après. Une hausse de tarif laisse
    un abonnement régulier ; un commerce aux montants variables ne l'est que par hasard."""
    close = [10 * abs(a - b) <= max(a, b) for a, b in zip(months, months[1:])]
    return 4 * sum(before or after for before, after in zip([False, *close], [*close, False])) >= 3 * len(months)


def _scheduled(conn: sqlite3.Connection, p: Period, shown: Period,
               account_ids: list[int] | None) -> tuple[int, dict[str, int]]:
    """Dépenses à échéance (loyer, abonnements) reconnues sur `p` : nombre de libellés débités pendant `shown`, et
    leur montant par jour.

    `recurring` retient les libellés stables pendant trois mois ; un commerce peut l'être un moment. On ne garde que
    ceux débités deux fois par mois au plus, et réguliers sur l'ensemble de `p`."""
    stable = [r["label_norm"] for r in recurring(conn, p, account_ids)]
    if not stable:
        return 0, {}
    where, params = scope_clause(p, account_ids)
    per_label: dict[str, list[tuple[str, int, int]]] = defaultdict(list)
    for label, day, cents, debits in conn.execute(
            f"""SELECT t.label_norm, t.budget_date, -SUM(t.amount_cents), SUM(t.amount_cents < 0)
                {_analysis_from(p)}
                WHERE {where} AND t.label_norm IN (SELECT value FROM json_each(?))
                  AND {_NATURE} IN ('expense', 'debit') GROUP BY 1, 2 ORDER BY 1, 2""",
            [*params, json.dumps(stable)]):
        per_label[label].append((day, cents, debits))
    labels, by_day = 0, defaultdict(int)
    start, end = shown.start.isoformat(), shown.end.isoformat()
    for rows in per_label.values():
        months: dict[str, int] = defaultdict(int)
        for day, cents, _ in rows:
            months[day[:7]] += cents
        if sum(debits for *_, debits in rows) <= 2 * len(months) and _regular(list(months.values())):
            during = [(day, cents) for day, cents, _ in rows if start <= day <= end]
            labels += bool(during)
            for day, cents in during:
                by_day[day] += cents
    return labels, by_day


def _weekdays(ops: _Operations, covered: Period, excluded: int, scheduled: dict[str, int]) -> dict:
    """Dépense moyenne par jour de la semaine (lundi en premier), hors dépenses à échéance, rapportée au nombre de ces
    jours réellement écoulés."""
    length = (covered.end - covered.start).days + 1
    first = covered.start.weekday()
    counts = [length // 7 + ((i - first) % 7 < length % 7) for i in range(7)]
    totals = [0] * 7
    start, end = covered.start.isoformat(), covered.end.isoformat()
    for sign, by_day in ((1, ops.spent), (-1, scheduled)):
        for day, cents in by_day.items():
            if start <= day <= end:
                totals[date.fromisoformat(day).weekday()] += sign * cents
    averages = [round(t / n) if n else 0 for t, n in zip(totals, counts, strict=True)]
    best = max(averages)
    return {"rows": [{"amount": a, "days": n} for a, n in zip(averages, counts, strict=True)],
            "top": averages.index(best) if best > 0 else None, "excluded": excluded, "start": covered.start,
            "end": covered.end}


# --- Taux d'épargne --------------------------------------------------------------------------------------

def _rate(savings: int, income: int) -> float | None:
    return round(savings / income, 4) if income > 0 else None


def _savings_rate(by_month: dict[str, list[int]]) -> dict:
    """Épargne nette rapportée aux revenus, par mois et sur la période ; sans revenu, pas de taux (et non 0 %)."""
    months = [{"month": k, "income": income, "savings": savings, "rate": _rate(savings, income)}
              for k, (income, savings) in by_month.items()]
    income, savings = sum(m["income"] for m in months), sum(m["savings"] for m in months)
    return {"months": months[-RATE_MONTHS:], "month_count": len(months), "income": income, "savings": savings,
            "average_rate": _rate(savings, income), "target": RATE_TARGET}


# --- Ensemble -----------------------------------------------------------------------------------------------

def summary(conn: sqlite3.Connection, p: Period, account_ids: list[int] | None, today: date) -> dict:
    """Données des six cartes de l'onglet Analyses ; None pour celles que la période ne permet pas de calculer."""
    result = {"today": today, "flow": _EMPTY_FLOW, "rhythm": None, "calendar": None, "weekdays": None, "breakdown": [],
              "savings_rate": _savings_rate({})}
    bounds = None if account_ids is not None and not account_ids else _bounds(conn, account_ids, real_dates=True)
    if bounds is None:
        return result
    first, last = bounds
    history = Period(*_bounds(conn, account_ids, real_dates=False))
    if p.start > max(last, history.end):
        return result
    span = Period(max(p.start, history.start), min(p.end, history.end))          # opérations comptées dans la période
    # Dernier mois de données, en cours ou non : s'il s'arrête trop tôt (même tolérance que l'onglet Budget), les jours
    # d'après sont inconnus.
    until = max(last, date.fromisoformat(last_covered(conn, account_ids) or last.isoformat()))
    known = min(today, _month_end(last))
    stale = (known - until).days > STALE_DAYS
    if stale:
        known = until
    covered = Period(max(p.start, first), min(p.end, known))                     # sa partie écoulée et connue
    elapsed = covered.start <= covered.end
    # Lecture élargie aux mois d'avant, qui donnent le rythme habituel.
    since = min(span.start, _shift_month(covered.end, -HISTORY_MONTHS)) if elapsed else span.start
    recent_from = _shift_month(covered.end, 1 - HABIT_MONTHS)
    ops = _Operations(conn, Period(since, max(span.end, covered.end)), account_ids, recent_from)
    if span.start <= span.end:
        categories, nets = _Categories(conn, history, account_ids), ops.by_category(span)
        breakdown = _breakdown(nets, categories)
        result.update(breakdown=breakdown, flow=_flow(nets, categories, breakdown),
                      savings_rate=_savings_rate(ops.by_month(span)))
    if elapsed:
        recent = Period(max(covered.start, recent_from), covered.end)
        # Un loyer ne se reconnaît pas sur un seul mois : les récurrences se cherchent sur l'année d'avant, et sur celle
        # d'après (les premiers mois de données n'ont pas de passé ; sur trop peu de mois, un commerce paraît stable).
        ahead = _shift_month(covered.end, RECURRING_MONTHS) - timedelta(days=1)
        habits = Period(min(recent.start, _shift_month(covered.end, -RECURRING_MONTHS)),
                        max(covered.end, min(last, ahead)))
        month = Period(covered.end.replace(day=1), _month_end(covered.end))
        rhythm = _rhythm(ops, first, last, covered.end,
                         covered.end == known and _month_key(known) == _month_key(today),
                         _paid_before(conn, month, account_ids))
        rhythm["stale"] = stale and covered.end == known
        result.update(rhythm=rhythm, calendar=_calendar(ops, p, covered),
                      weekdays=_weekdays(ops, recent, *_scheduled(conn, habits, recent, account_ids)))
    return result
