"""Bilan d'une année : totaux comparés aux mêmes dates de l'année précédente, podium et faits marquants.

Période couverte : du 1er janvier au 31 décembre, réduite à ce que les données couvrent vraiment. L'année en cours
s'arrête à la dernière opération connue (jamais après `today`) ; une année où les données commencent ou s'arrêtent
est coupée au même endroit. Un mois sans aucune opération sur un compte courant est un relevé manquant, pas un mois
sans dépense : il ne compte ni dans les jours, ni dans les mois, et empêche la comparaison.

Les opérations de l'année sont lues une seule fois (quelques milliers de lignes) et servent à tous les faits ; le
reste est agrégé en SQL. Tout est en centimes, rien n'est écrit ; les dépenses sont positives (remboursements déduits).
"""
import re
import sqlite3
from collections import defaultdict
from collections.abc import Container
from datetime import date, timedelta
from itertools import groupby
from statistics import median_low
from typing import NamedTuple

from app.analytics.budget import merchant_name
from app.analytics.periods import Period, clip_month, month_keys
from app.analytics.recurring import recurring
from app.analytics.totals import ANALYSIS_FROM, EFFECTIVE_KIND, SIGNED_AMOUNT, scope_clause

MIN_YEAR, MAX_YEAR = 1900, 2200
EDGE_DAYS = 7                   # une semaine sans opération au bord d'une année n'est pas un trou dans les données
PODIUM = 3
# Une charge récurrente est débitée une fois par mois : un commerce fréquenté plus souvent, dont le total mensuel se
# trouve stable, reste un commerce.
MAX_DEBITS_PER_MONTH = 1.5
FACTS = ("favorite", "costliest", "largest", "top_day", "quiet_month", "busy_month", "no_spend", "recurring",
         "automatic", "receipts")

# Montant d'une opération selon son `kind` effectif ; à classer (NULL) : sa valeur absolue, le signe est lu à part.
_CENTS = f"""CASE ({EFFECTIVE_KIND}) WHEN 'expense' THEN {SIGNED_AMOUNT['expense']}
    WHEN 'income' THEN {SIGNED_AMOUNT['income']} WHEN 'savings' THEN {SIGNED_AMOUNT['savings']}
    ELSE ABS(t.amount_cents) END"""
_ROOT = "COALESCE(c.parent_id, c.id)"
# Libellés normalisés qui ne désignent pas un commerce : virements, prélèvements, retraits, chèques, frais.
_NOT_A_SHOP = re.compile(r"^(VIR|VIREMENT|PRLV|PRELEVEMENT|RETRAIT|CHEQUE|CHQ|ECH|ECHEANCE|F COTIS|COTIS\w*|FRAIS|"
                         r"COMMISSIONS?|INTERETS?|AGIOS)\b")
# Prélèvements : deux contrats chez un même créancier donnent deux débits par mois sous le même libellé.
_DIRECT_DEBIT = re.compile(r"^(PRLV|PRELEVEMENT|ECH|ECHEANCE|F COTIS|COTIS\w*)\b")


def year_before(d: date) -> date:
    """Même jour un an plus tôt (le 29 février devient le 28)."""
    return d.replace(year=d.year - 1, day=28) if (d.month, d.day) == (2, 29) else d.replace(year=d.year - 1)


def _month_key(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def _next_month(d: date) -> date:
    return date(d.year + 1, 1, 1) if d.month == 12 else date(d.year, d.month + 1, 1)


def _scope(p: Period, account_ids: list[int] | None, real_dates: bool = False) -> tuple[str, list]:
    """`scope_clause`, lu par l'index des dates : le « + » écarte ceux de `mirror_of` (presque toujours NULL) et des
    comptes, que SQLite choisirait sinon ; il relirait tout l'historique pour une année, ou pour chaque mois couvert."""
    where, params = scope_clause(p, account_ids, include_mirrors=True, real_dates=real_dates)
    return f"{where.replace('t.account_id IN', '+t.account_id IN')} AND +t.mirror_of IS NULL", params


# --- Couverture des données ---------------------------------------------------------------------------

class Coverage:
    """Mois où le périmètre a des opérations, jusqu'à `today` (les dates à venir ou absurdes sont ignorées)."""

    def __init__(self, conn: sqlite3.Connection, account_ids: list[int] | None, today: date):
        self.months: set[str] = set()
        self.first: date | None = None
        self.last: date | None = None
        self.checking = account_ids is None     # un compte courant bouge chaque mois : un mois vide y est un trou
        if account_ids is not None:
            if not account_ids:
                return
            self.checking = bool(conn.execute(
                f"SELECT 1 FROM accounts WHERE kind = 'checking' AND id IN ({','.join('?' * len(account_ids))}) "
                "LIMIT 1", account_ids).fetchone())

        def edge(p: Period, order: str) -> date | None:
            where, params = _scope(p, account_ids, real_dates=True)
            row = conn.execute(f"SELECT t.op_date FROM transactions t JOIN accounts a ON a.id = t.account_id "
                               f"WHERE {where} ORDER BY t.op_date {order} LIMIT 1", params).fetchone()
            return date.fromisoformat(row[0]) if row else None

        # Un saut d'index par mois couvert, au lieu de relire toutes les opérations.
        day = self.first = edge(Period(date(MIN_YEAR, 1, 1), today), "ASC")
        while day is not None:
            self.months.add(_month_key(day))
            following = _next_month(day)
            day = edge(Period(following, today), "ASC") if following <= today else None
        if self.first is not None:
            self.last = edge(Period(self.first, today), "DESC")

    def years(self) -> list[int]:
        return sorted({int(month[:4]) for month in self.months})

    def period(self, year: int, today: date) -> Period:
        """Partie de `year` couverte par les données (`year` doit avoir au moins une opération)."""
        start, end = date(year, 1, 1), date(year, 12, 31)
        if self.first > start + timedelta(days=EDGE_DAYS):
            start = self.first
        if self.last < (end if year == today.year else end - timedelta(days=EDGE_DAYS)):
            end = self.last
        return Period(start, end)

    def gaps(self, p: Period) -> list[str]:
        return [m for m in month_keys(p) if m not in self.months] if self.checking else []


# --- Lecture des opérations ---------------------------------------------------------------------------

class Op(NamedTuple):
    day: str                # jour où l'opération est comptée
    paid: str               # date du relevé
    label: str              # libellé normalisé
    raw: str                # libellé de la banque
    category: int | None
    root: int | None        # catégorie racine
    kind: str | None        # `kind` effectif ; None : à classer
    cents: int              # montant selon `kind` (voir _CENTS)
    debit: int              # 1 pour un débit
    auto: int               # 1 si classée sans intervention

    @property
    def spending(self) -> bool:
        """Dépense au sens de totals() : catégorie de dépense, ou débit à classer."""
        return self.kind == "expense" or (self.kind is None and self.debit == 1)


def _operations(conn, p: Period, account_ids) -> list[Op]:
    where, params = _scope(p, account_ids)
    return [Op._make(row) for row in conn.execute(
        f"""SELECT t.budget_date, t.op_date, t.label_norm, t.label, t.category_id, {_ROOT}, ({EFFECTIVE_KIND}), {_CENTS},
                   t.amount_cents < 0, COALESCE(t.classified_by IN ('rule', 'model', 'pair'), 0)
            {ANALYSIS_FROM} WHERE {where} ORDER BY t.budget_date, t.id""", params)]


def _grouped(conn, p: Period, account_ids) -> list[tuple]:
    """(racine, `kind`, débit, centimes) : de quoi calculer totaux et catégories d'une période de comparaison."""
    where, params = _scope(p, account_ids)
    return conn.execute(f"SELECT {_ROOT}, ({EFFECTIVE_KIND}), t.amount_cents < 0, SUM({_CENTS}) {ANALYSIS_FROM} "
                        f"WHERE {where} GROUP BY 1, 2, 3", params).fetchall()


# --- Chiffres -----------------------------------------------------------------------------------------

def _figures(groups: list[tuple]) -> dict:
    """Totaux (mêmes définitions que `totals()`) à partir de lignes (racine, `kind`, débit, centimes)."""
    by_kind: dict[tuple, int] = defaultdict(int)
    for _, kind, debit, cents in groups:
        by_kind[(kind, debit) if kind is None else kind] += cents
    to_sort, income, savings = by_kind[None, 1], by_kind["income"], by_kind["savings"]
    return {"expenses": by_kind["expense"] + to_sort, "income": income, "savings": savings,
            "rate": savings / income if income > 0 else None,
            "unclassified_debits": to_sort, "unclassified_credits": by_kind[None, 0]}


def _by_root(groups: list[tuple]) -> dict[int, int]:
    """Dépenses par catégorie racine (« À classer » n'en est pas une)."""
    roots: dict[int, int] = defaultdict(int)
    for root, kind, _, cents in groups:
        if kind == "expense":
            roots[root] += cents
    return roots


def _comparison(cover: Coverage, p: Period) -> dict:
    """Les mêmes dates un an plus tôt, ou la raison qui empêche une comparaison juste : « no_data » (rien à ces
    dates), « starts » (les données commencent après) ou « gap » (mois sans opération, d'un côté ou de l'autre)."""
    ref = Period(year_before(p.start), year_before(p.end))
    result = {"year": ref.start.year, "start": ref.start, "end": ref.end, "available": False, "reason": None,
              "since": None, "months": [], "totals": None}
    gaps = cover.gaps(ref) + cover.gaps(p)
    if cover.first > ref.end or not cover.months.intersection(month_keys(ref)):
        result["reason"] = "no_data"
    elif cover.first > ref.start + timedelta(days=EDGE_DAYS):
        result |= {"reason": "starts", "since": cover.first}
    elif gaps:
        result |= {"reason": "gap", "months": gaps}
    else:
        result["available"] = True
    return result


def _podium(groups: list[tuple], before: list[tuple] | None, names: dict[int, str], to_sort: int) -> list[dict]:
    """Catégories racines les plus lourdes, et leur montant un an plus tôt (None sans comparaison). Part calculée hors
    catégories remboursées au-delà de leurs dépenses, comme dans la vue d'ensemble : sinon elle dépasserait 100 %."""
    past = None if before is None else _by_root(before)
    spent = [(root, cents) for root, cents in _by_root(groups).items() if cents > 0]
    total = to_sort + sum(cents for _, cents in spent)
    top = sorted(spent, key=lambda item: (-item[1], names[item[0]]))[:PODIUM]
    return [{"id": root, "name": names[root], "amount": cents, "share": cents / total,
             "previous": None if past is None else past.get(root, 0)} for root, cents in top]


def _months(ops: list[Op], year: int, p: Period, gaps: list[str]) -> list[dict]:
    """Dépenses et revenus des douze mois ; None pour un mois à venir ou sans données."""
    sums: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for op in ops:
        if op.spending:
            sums[op.day[:7]][0] += op.cents
        elif op.kind == "income":
            sums[op.day[:7]][1] += op.cents
    covered = set(month_keys(p)) - set(gaps)
    rows = []
    for number in range(1, 13):
        key = f"{year:04d}-{number:02d}"
        expenses, income = sums[key] if key in covered else (None, None)
        rows.append({"month": key, "expenses": expenses, "income": income})
    return rows


# --- Faits marquants ----------------------------------------------------------------------------------

def _charges(conn, window: Period, spending: list[Op], account_ids) -> dict[str, dict[str, int]]:
    """Dépenses récurrentes (`recurring`) réellement débitées une fois par mois, ou prélevées (deux contrats ont parfois
    le même libellé) : {libellé: {mois: centimes débités}}, les mois dans l'ordre."""
    debits: dict[str, int] = defaultdict(int)
    months: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for op in spending:
        if op.debit:
            debits[op.label] += 1
            months[op.label][op.day[:7]] += op.cents
    return {label: months[label] for label in (r["label_norm"] for r in recurring(conn, window, account_ids))
            if 0 < debits[label] and (_DIRECT_DEBIT.match(label)
                                      or debits[label] <= MAX_DEBITS_PER_MONTH * len(months[label]))}


def _recurring_cost(charges: dict[str, dict[str, int]], spending: list[Op], p: Period) -> dict | None:
    paid = [op for op in spending if op.label in charges]
    if not paid:
        return None
    # En cours : débitée ce mois-ci ou le précédent. Prix actuel : médiane des trois derniers mois débités ; la moyenne
    # de recurring() porte sur sa période stable, qui s'arrête à une hausse de tarif.
    since = _month_key(p.end.replace(day=1) - timedelta(days=1))
    prices = {label: median_low(list(months.values())[-3:]) for label, months in charges.items() if max(months) >= since}
    per_month = sum(prices.values())
    # Début janvier, une charge en cours peut n'avoir pas encore été débitée dans l'année : elle compte quand même.
    return {"count": len({op.label for op in paid} | prices.keys()), "active": len(prices),
            "paid": sum(op.cents for op in paid), "per_month": per_month, "yearly": per_month * 12}


def _search(name: str, raw: str) -> str | None:
    """Texte à chercher dans Transactions pour retrouver ce commerce ; None s'il n'est pas tel quel dans le libellé."""
    return name if name.lower() in raw.lower() else None


def _merchants(variable: list[Op]) -> list[dict]:
    """Commerces de l'année ; un même commerce payé de deux façons (carte, téléphone) est réuni."""
    found: dict[str, dict] = {}
    names: dict[str, str | None] = {}
    for op in variable:
        if op.label not in names:
            names[op.label] = None if _NOT_A_SHOP.match(op.label) else merchant_name(op.label)
        name = names[op.label]
        if not name:                        # pas un commerce, ou libellé réduit à une référence
            continue
        if name not in found:
            found[name] = {"name": name, "search": name, "count": 0, "amount": 0}
        shop = found[name]
        if shop["search"] and not _search(name, op.raw):
            shop["search"] = None           # la recherche ne retrouverait qu'une partie des passages
        shop["count"] += op.debit
        shop["amount"] += op.cents
    return [shop for shop in found.values() if shop["count"] and shop["amount"] > 0]


def _largest(variable: list[Op], names: dict[int, str]) -> dict | None:
    """Plus grosse opération de dépense hors charges récurrentes (la plus ancienne à montant égal)."""
    op = max((op for op in variable if op.debit), key=lambda op: op.cents, default=None)
    if op is None:
        return None
    name = merchant_name(op.label) or op.raw
    return {"name": name, "search": _search(name, op.raw), "amount": op.cents, "date": op.paid,
            "category": names.get(op.category)}


def _top_day(spending: list[Op], charges: Container[str]) -> dict | None:
    """Jour où les dépenses nettes sont les plus fortes ; un remboursement du même jour vient d'abord en déduction des
    autres dépenses, la part récurrente ne dépasse donc jamais le total."""
    best = None
    for day, group in groupby(spending, key=lambda op: op.day):
        ops = list(group)
        cents = sum(op.cents for op in ops)
        if cents > (best["amount"] if best else 0):
            best = {"date": day, "amount": cents, "count": sum(op.debit for op in ops),
                    "recurring": min(cents, sum(op.cents for op in ops if op.label in charges))}
    return best


def _month_extremes(months: list[dict], p: Period) -> tuple[dict | None, dict | None]:
    """Mois complets le moins et le plus dépensier ; rien si tous se valent ou s'il y en a moins de deux."""
    full = []
    for row in months:
        first = date.fromisoformat(f"{row['month']}-01")
        if row["expenses"] is not None and p.start <= first and _next_month(first) - timedelta(days=1) <= p.end:
            full.append({"month": row["month"], "amount": row["expenses"]})
    if len({row["amount"] for row in full}) < 2:
        return None, None
    return min(full, key=lambda row: row["amount"]), max(full, key=lambda row: row["amount"])


def _no_spend(variable: list[Op], p: Period, gaps: list[str]) -> dict:
    """Jours sans dépense, hors prélèvements récurrents, et leur plus longue série (la première à longueur égale)."""
    spent = {op.paid for op in variable if op.debit}
    missing, days, quiet = set(gaps), 0, 0
    best: list[date] = []
    run: list[date] = []
    for offset in range((p.end - p.start).days + 1):
        day = p.start + timedelta(days=offset)
        known = _month_key(day) not in missing
        days += known
        if known and day.isoformat() not in spent:
            quiet += 1
            run.append(day)
            best = run if len(run) > len(best) else best
        else:
            run = []
    return {"days": quiet, "of": days,
            "streak": {"length": len(best), "start": best[0], "end": best[-1]} if best else None}


def _receipts(conn, p: Period) -> dict | None:
    """Tickets lus de la période (comme dans l'onglet Courses, ils ne dépendent pas du choix des comptes)."""
    counted = "SELECT r.id FROM receipts r WHERE r.status = 'ok' AND date(r.purchased_at) BETWEEN ? AND ?"
    bounds = [p.start.isoformat(), p.end.isoformat()]
    count = conn.execute(f"SELECT COUNT(*) FROM ({counted})", bounds).fetchone()[0]
    if not count:
        return None
    # Dans combien de tickets : la quantité mélangerait des kilos et des unités.
    item = conn.execute(f"SELECT l.label, COUNT(DISTINCT l.receipt_id) FROM receipt_lines l "
                        f"WHERE l.receipt_id IN ({counted}) AND l.kind = 'item' GROUP BY 1 "
                        "HAVING COUNT(DISTINCT l.receipt_id) > 1 ORDER BY 2 DESC, 1 LIMIT 1", bounds).fetchone()
    family = conn.execute(f"SELECT f.id, f.name, SUM(l.amount_cents) FROM receipt_lines l "
                          f"JOIN aisles s ON s.id = l.aisle_id JOIN aisle_families f ON f.id = s.family_id "
                          f"WHERE l.receipt_id IN ({counted}) GROUP BY 1 HAVING SUM(l.amount_cents) > 0 "
                          "ORDER BY 3 DESC, f.position LIMIT 1", bounds).fetchone()
    return {"count": count, "item": {"label": item[0], "count": item[1]} if item else None,
            "family": {"id": family[0], "name": family[1], "amount": family[2]} if family else None}


def _facts(conn, window: Period, window_ops: list[Op], p: Period, months: list[dict], gaps: list[str],
           names: dict[int, str], account_ids) -> dict:
    charges = _charges(conn, window, [op for op in window_ops if op.spending], account_ids)
    ops = _since(window_ops, p.start)
    spending = [op for op in ops if op.spending]
    variable = [op for op in spending if op.label not in charges]
    merchants = _merchants(variable)
    quiet, busy = _month_extremes(months, p)
    auto = sum(op.auto for op in ops)
    return {
        "favorite": min(merchants, key=lambda m: (-m["count"], -m["amount"], m["name"]), default=None),
        "costliest": min(merchants, key=lambda m: (-m["amount"], m["name"]), default=None),
        "largest": _largest(variable, names),
        "top_day": _top_day(spending, charges),
        "quiet_month": quiet, "busy_month": busy,
        "no_spend": _no_spend(variable, p, gaps) if spending else None,
        "recurring": _recurring_cost(charges, spending, p),
        "automatic": {"count": auto, "operations": len(ops), "ratio": auto / len(ops)} if auto else None,
        "receipts": _receipts(conn, p),
    }


# --- Bilan --------------------------------------------------------------------------------------------

def _since(ops: list[Op], start: date) -> list[Op]:
    first = start.isoformat()
    return [op for op in ops if op.day >= first]


def review(conn: sqlite3.Connection, year: int | None, account_ids: list[int] | None, today: date) -> dict:
    """Bilan de `year` ; sans année, celle de `today` si elle a des données, sinon la dernière qui en a."""
    cover = Coverage(conn, account_ids, today)
    years = cover.years()
    if year is None:
        year = years[-1] if years else today.year
    result = {"year": year, "years": years, "today": today, "empty": year not in years, "in_progress": False,
              "partial_start": False, "partial_end": False, "start": None, "end": None, "days": 0, "gaps": [],
              "totals": None, "comparison": None, "per_day": None, "podium": [], "months": [],
              "facts": dict.fromkeys(FACTS)}
    if result["empty"]:
        return result
    p = cover.period(year, today)
    gaps = cover.gaps(p)
    # Les douze mois qui finissent avec la période : en début d'année, les charges récurrentes se reconnaissent à
    # ceux d'avant.
    end_month = p.end.replace(day=1)
    window = Period(_next_month(end_month.replace(year=end_month.year - 1)), p.end)
    window_ops = _operations(conn, window, account_ids)
    ops = _since(window_ops, p.start)
    groups = [(op.root, op.kind, op.debit, op.cents) for op in ops]
    names = dict(conn.execute("SELECT id, name FROM categories"))

    comparison, before = _comparison(cover, p), None
    if comparison["available"]:
        before = _grouped(conn, Period(comparison["start"], comparison["end"]), account_ids)
        comparison["totals"] = _figures(before)
    figures = _figures(groups)
    months = _months(ops, year, p, gaps)
    days = sum((m.end - m.start).days + 1 for m in (clip_month(p, k) for k in month_keys(p) if k not in gaps))
    partial_end = p.end < date(year, 12, 31)
    return result | {
        "in_progress": partial_end and year == today.year,
        "partial_start": p.start > date(year, 1, 1), "partial_end": partial_end,
        "start": p.start, "end": p.end, "days": days, "gaps": gaps,
        "totals": figures, "comparison": comparison, "per_day": round(figures["expenses"] / days),
        "podium": _podium(groups, before, names, figures["unclassified_debits"]), "months": months,
        "facts": _facts(conn, window, window_ops, p, months, gaps, names, account_ids),
    }
