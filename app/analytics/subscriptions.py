"""Abonnements et charges fixes : prélèvements réguliers, échéances à venir et alertes.

L'analyse porte sur les `WINDOW_MONTHS` mois avant `today`, quelle que soit la période affichée. Les débits (hors
épargne et hors jambes miroir) sont regroupés par compte et par libellé normalisé, puis :

- cadence : écart médian entre deux prélèvements, avec une tolérance pour les week-ends et les mois courts ;
- montant : stable par paliers (une hausse de tarif ne casse donc rien), sinon « variable » s'il reste proche de ses
  voisins (±25 % pour un prélèvement bancaire ou une charge, ±10 % pour tout le reste, dont les achats par carte) ;
- plusieurs abonnements sous un même libellé (opérateur, intermédiaire de paiement) : à défaut de rythme commun, un
  abonnement par montant, avec des critères plus sévères.

Un achat par carte n'est retenu que si son rythme ET son montant sont réguliers : boulangerie, essence et courses
n'en sont pas. Tout est en centimes positifs et rien n'est écrit en base.
"""
import calendar
import hashlib
import re
import sqlite3
from bisect import insort
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from itertools import pairwise
from statistics import median, median_high, median_low
from typing import NamedTuple

from app.analytics.budget import merchant_name
from app.analytics.periods import Period
from app.analytics.totals import ANALYSIS_FROM, EFFECTIVE_KIND, scope_clause
from app.store.repo import fold

WINDOW_MONTHS = 24
WINDOW_MARGIN = 31              # jours de plus : une échéance annuelle en retard garde ses deux occurrences
HISTORY = 12                    # montants renvoyés par abonnement
UPCOMING_DAYS = 30

DUPLICATE_DAYS = 3              # même libellé, même montant, à 3 jours d'écart au plus
DUPLICATE_MIN = 500
DUPLICATE_MAX_COUNT = 3         # au-delà, c'est une habitude (tickets, cantine), pas une erreur
RECENT_DAYS = 90                # débits en double et montants inhabituels
UNUSUAL_MIN = 5000
UNUSUAL_FACTOR = 3
UNUSUAL_HISTORY = 5
INCREASE_DAYS = 183
INCREASE_MIN_YEARLY = 100       # une hausse de moins de 1 € par an ne vaut pas une alerte
ONE_OFF_FACTOR = 3              # un seul montant 3 fois plus haut ou plus bas : un accident, pas un nouveau tarif
NEW_DAYS = 100
CLOSED_DAYS = 120               # compte sans nouvelles depuis tout ce temps alors qu'un autre est suivi : abandonné
SEARCH_MAX = 100                # l'onglet Transactions refuse les recherches trop longues


class Cadence(NamedTuple):
    id: str
    months: int                 # pas calendaire (0 : en jours)
    days: float                 # durée moyenne
    middle: tuple[int, int]     # écart médian accepté
    loose: tuple[int, int]      # écart normal entre deux prélèvements
    tight: tuple[int, int]      # idem quand le reste est moins sûr (montants mêlés, deux occurrences)
    grace: int                  # jours de patience avant « en retard »
    late: int                   # retard au-delà duquel l'abonnement est considéré comme terminé
    per_year: int


CADENCES = (
    Cadence("weekly", 0, 7, (6, 8), (5, 9), (6, 8), 3, 14, 52),
    Cadence("monthly", 1, 30.44, (27, 34), (24, 38), (26, 35), 7, 35, 12),
    Cadence("quarterly", 3, 91.3, (84, 98), (80, 102), (86, 97), 12, 45, 4),
    Cadence("yearly", 12, 365.25, (350, 380), (340, 390), (362, 368), 20, 60, 1),
)

_FIXED_CHARGE = re.compile(r"\b(LOGEMENT|LOYERS?|IMPOTS?|TAXES?|ENERGIE|ELECTRICITE|GAZ|EAU|ASSURANCES?"
                           r"|FRAIS BANCAIRES|CREDITS?|PRETS?(?!.A.PORTER)|EMPRUNTS?)\b")
_DEBIT_ORDER = re.compile(r"\b(PRLV|PRELEVEMENT|COTIS|COTISATION|ECHEANCE|ABONNEMENT)\b")
_WITHDRAWAL = re.compile(r"^(RETRAIT|DAB)\b")
_TRANSFER_PREFIX = re.compile(r"^VIR(EMENT)?( (SEPA|INST|RECU|DE))*\s+")


class Op(NamedTuple):
    id: int
    account_id: int
    day: int                    # date.toordinal()
    cents: int                  # toujours positif
    category_id: int | None


class Occurrence:
    """Un prélèvement ; `count` > 1 si le même montant est passé plusieurs fois à quelques jours d'écart."""
    __slots__ = ("day", "cents", "op", "count")

    def __init__(self, op: Op):
        self.day, self.cents, self.op, self.count = op.day, op.cents, op, 1


@dataclass
class Series:
    account_id: int
    label: str
    occurrences: list[Occurrence]
    cadence: Cadence
    variable: bool
    levels: list[int]           # tarif à chaque occurrence, voir `_levels`
    amount: int = 0             # montant attendu la prochaine fois
    status: str = "active"      # active, late, ended
    due: int = 0                # échéance qui suit la dernière occurrence
    next: int | None = None     # prochaine échéance utile (None si terminé)
    skip: int = 0               # échéances passées, sans doute prélevées, entre `due` et `next`

    @property
    def first(self) -> Occurrence:
        return self.occurrences[0]

    @property
    def last(self) -> Occurrence:
        return self.occurrences[-1]

    @property
    def yearly(self) -> int:
        return self.amount * self.cadence.per_year

    @property
    def monthly(self) -> int:
        return (self.yearly + 6) // 12


def is_fixed_charge(category: str | None, parent: str | None = None) -> bool:
    """Charge fixe (logement, impôts, énergie, assurance, frais bancaires, crédit) plutôt qu'abonnement,
    d'après le nom de la catégorie ou de sa racine. Une opération à classer est un abonnement."""
    return any(name and _FIXED_CHARGE.search(fold(name)) for name in (category, parent))


# --- Dates --------------------------------------------------------------------------------------

def _add_months(d: date, n: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 + n, 12)
    return date(y, m + 1, min(d.day, calendar.monthrange(y, m + 1)[1]))


def _advance(day: int, cadence: Cadence, steps: int = 1) -> int:
    if cadence.months:
        return _add_months(date.fromordinal(day), cadence.months * steps).toordinal()
    return day + int(cadence.days) * steps


def _month_days(d: date) -> int:
    return calendar.monthrange(d.year, d.month)[1]


def _due(occurrences: list[Occurrence], cadence: Cadence, skip: int = 0) -> int:
    """Prochaine échéance, ou celle qui la suit de `skip` cadences : les trois derniers prélèvements projetés, date
    médiane. Un report de week-end ou un mois court ne décale donc pas l'estimation."""
    last = occurrences[-1].day
    if cadence.months:
        # Même jour chaque mois, ou le dernier des mois plus courts : un loyer du 31 prélevé le 30 avril l'est le 31 mai.
        days = [date.fromordinal(o.day) for o in occurrences[-3:]]
        usual = max(d.day for d in days)
        if all(d.day == min(usual, _month_days(d)) for d in days):
            month = _add_months(days[-1].replace(day=1), cadence.months * (1 + skip))
            return month.replace(day=min(usual, _month_days(month))).toordinal()
    projected = [_advance(o.day, cadence, round((last - o.day) / cadence.days) + 1 + skip) for o in occurrences[-3:]]
    return max(median_high(projected), last + 1)


# --- Détection ----------------------------------------------------------------------------------

def _occurrences(ops: Iterable[Op]) -> list[Occurrence]:
    """Prélèvements distincts : un même montant répété à quelques jours d'écart ne compte qu'une fois (débit en
    double) ou s'additionne si c'est l'habitude (deux forfaits au même prix)."""
    found: list[Occurrence] = []
    latest: dict[int, Occurrence] = {}
    for op in ops:
        same = latest.get(op.cents)
        if same is not None and op.day - same.day <= DUPLICATE_DAYS:
            same.count += 1
            continue
        latest[op.cents] = occurrence = Occurrence(op)
        found.append(occurrence)
    if median_low([o.count for o in found]) > 1:
        for o in found:
            o.cents *= o.count
    return found


def _rhythm(occurrences: list[Occurrence], lenient: bool, tight: bool = False) -> Cadence | None:
    """Cadence déduite de l'écart médian, si presque tous les écarts la respectent."""
    if len(occurrences) < 2:
        return None
    gaps = [b.day - a.day for a, b in pairwise(occurrences)]
    middle = median(gaps)
    cadence = next((c for c in CADENCES if c.middle[0] <= middle <= c.middle[1]), None)
    if cadence is None:
        return None
    if cadence.id == "weekly":
        if sum(o.count > 1 for o in occurrences) > len(occurrences) // 5 or (len(occurrences) < 6 and not lenient):
            return None
    if len(occurrences) < (2 if cadence.id == "yearly" else 3):
        return None
    low, high = cadence.tight if tight or (len(occurrences) == 2 and not lenient) else cadence.loose
    early, missed = sum(g < low for g in gaps), sum(g > high for g in gaps)
    if lenient and not tight:
        regular = early <= len(gaps) // 6 and early + missed <= len(gaps) // 3
    else:
        regular = not early and missed <= len(gaps) // 5
    return cadence if regular else None


def _close(a: int, b: int, percent: int) -> bool:
    return abs(a - b) * 100 <= percent * min(a, b)


def _levels(cents: list[int], lenient: bool) -> list[int]:
    """Tarif en vigueur à chaque prélèvement : un écart isolé (dépassement de forfait, remise d'un mois), suivi d'un
    retour au même montant, n'est pas un changement de tarif."""
    levels = [cents[i - 1] if 0 < i < len(cents) - 1 and cents[i - 1] == cents[i + 1] else c
              for i, c in enumerate(cents)]
    isolated = sum(a != b for a, b in zip(cents, levels, strict=True))
    return levels if lenient and isolated <= len(cents) // 5 else cents


def _variability(cents: list[int], levels: list[int], cadence: Cadence, lenient: bool, outliers: int) -> bool | None:
    """False : montant stable par paliers ; True : montant variable ; None : trop irrégulier.
    `outliers` : un montant sur `outliers` peut s'écarter (régularisation, prime)."""
    if cadence.id == "yearly":                      # peu d'occurrences : chaque montant doit être proche du précédent
        if not all(_close(a, b, 25 if lenient else 5) for a, b in pairwise(cents)):
            return None
        return False
    steps = [(a, b) for a, b in pairwise(levels) if a != b]
    if len(steps) <= max(1, (len(cents) - 1) // 4) and (lenient or all(_close(a, b, 60) for a, b in steps)):
        return False
    spread = 25 if lenient else 10
    # Comparaison aux voisins (deux avant, deux après) : une dérive lente ou saisonnière reste acceptée.
    far = 0
    for i, c in enumerate(cents):
        middle = median(cents[max(0, i - 2):i + 3])
        far += abs(c - middle) * 100 > spread * middle
    return True if far <= (len(cents) // outliers if lenient else 0) else None


def _series(occurrences: list[Occurrence], label: str, lenient: bool, tight: bool = False,
            outliers: int = 5) -> Series | None:
    cadence = _rhythm(occurrences, lenient, tight)
    if cadence is None:
        return None
    cents = [o.cents for o in occurrences]
    levels = _levels(cents, lenient)
    variable = _variability(cents, levels, cadence, lenient, outliers)
    if variable is None:
        return None
    return Series(occurrences[0].op.account_id, label, occurrences, cadence, variable, levels)


def _split_by_amount(occurrences: list[Occurrence], label: str, lenient: bool) -> list[Series]:
    """Plusieurs abonnements sous un même libellé : un par montant exact, prolongé par le montant qui prend sa suite
    à la bonne date (hausse de tarif)."""
    by_amount: dict[int, list[Occurrence]] = defaultdict(list)
    for o in occurrences:
        by_amount[o.cents].append(o)
    if max(map(len, by_amount.values())) < 3:
        return []
    groups = sorted(by_amount.values(), key=lambda g: g[0].day)
    minimum = 3 if lenient else 5
    found, used = [], set()
    for index, group in enumerate(groups):
        if index in used or len(group) < 3:
            continue
        cadence = _rhythm(group, lenient, tight=True)
        if cadence is None:
            continue
        chain, members = list(group), {index}
        for other in range(index + 1, len(groups)):
            follower = groups[other]
            if (other not in used and cadence.tight[0] <= follower[0].day - chain[-1].day <= cadence.tight[1]
                    and _close(follower[0].cents, chain[-1].cents, 40)
                    and (len(follower) == 1 or _rhythm(chain + follower, lenient, tight=True))):
                chain += follower
                members.add(other)
        series = _series(chain, label, lenient, tight=True) if len(chain) >= minimum else None
        if series:
            found.append(series)
            used |= members
    return found


def _detect(ops: list[Op], label: str, lenient: bool, outliers: int = 5) -> list[Series]:
    """Séries régulières d'un même libellé sur un même compte (en général zéro ou une)."""
    occurrences = _occurrences(ops)
    whole = _series(occurrences, label, lenient, outliers=outliers)
    if whole:
        return [whole]
    if lenient:                 # sans les montants hors norme (régularisation, prime versée à part)
        middle = median(o.cents for o in occurrences)
        usual = [o for o in occurrences if middle <= 2 * o.cents and o.cents <= 2 * middle]
        if 0 < len(occurrences) - len(usual) <= max(1, len(occurrences) // 5):
            trimmed = _series(usual, label, lenient, outliers=outliers)
            if trimmed:
                return [trimmed]
    return _split_by_amount(occurrences, label, lenient)


# --- État d'une série ---------------------------------------------------------------------------

def _last_step(series: Series) -> int:
    """Indice de la première occurrence au tarif actuel (0 si le montant n'a jamais changé)."""
    levels = series.levels
    return next((i for i in range(len(levels) - 1, 0, -1) if levels[i] != levels[i - 1]), 0)


def _is_one_off(series: Series, step: int) -> bool:
    """Le dernier montant est isolé et sans rapport avec le tarif d'avant."""
    if not step or step != len(series.levels) - 1:
        return False
    old, new = series.levels[step - 1], series.levels[step]
    return new > ONE_OFF_FACTOR * old or old > ONE_OFF_FACTOR * new


def _evaluate(series: Series, covered: int, closed: bool, today: int) -> None:
    """Montant attendu, prochaine échéance et statut, sachant que le compte est connu jusqu'à `covered` ; `closed` :
    compte abandonné, dont les échéances passées n'ont sans doute pas eu lieu."""
    cadence, step = series.cadence, _last_step(series)
    if series.variable:
        series.amount = int(median(o.cents for o in series.occurrences[-6:]))
    else:
        series.amount = series.levels[step - 1] if _is_one_off(series, step) else series.last.cents
        # Deuxième ligne au même prix, ajoutée en route : `_occurrences` ne l'a pas comptée (l'habitude, sur tout
        # l'historique, est d'une seule), mais trois échéances de suite en font la règle.
        recent = series.occurrences[-3:]
        if len(recent) == 3 and series.last.cents == series.last.op.cents:
            series.amount *= min(o.count for o in recent)
    series.due = due = _due(series.occurrences, cadence)
    if covered - due > cadence.late or (closed and today - due > cadence.grace):
        series.status = "ended"
        return
    series.next = due
    if covered - due > cadence.grace:
        series.status = "late"
    elif due < today and (covered < due or today - due > cadence.grace):
        # Échéance passée que les relevés importés ne couvrent pas encore : sans doute déjà prélevée.
        series.skip = 1
        while (following := _due(series.occurrences, cadence, series.skip)) < today:
            series.skip += 1
        series.next = following


# --- Alertes ------------------------------------------------------------------------------------

def _hash(*parts) -> str:
    return hashlib.sha256("\x1f".join(map(str, parts)).encode()).hexdigest()[:16]


def _increase(series: Series, today: int) -> tuple[int, Occurrence] | None:
    """(ancien montant, première occurrence au nouveau) si le tarif a monté récemment."""
    step = _last_step(series)
    if series.variable or not step or series.status == "ended" or _is_one_off(series, step):
        return None
    before, now = series.levels[max(0, step - 6):step], series.occurrences[step]
    # Un retour au prix habituel (fin d'une remise ponctuelle) n'est pas une hausse.
    if (now.cents <= max(before) or today - now.day > INCREASE_DAYS
            or (now.cents - before[-1]) * series.cadence.per_year < INCREASE_MIN_YEARLY):
        return None
    return before[-1], now


def _duplicates(ops: list[Op], today: int) -> list[list[Op]]:
    """Débits probablement en double d'un même libellé sur un même compte, sauf si c'est son habitude."""
    episodes: list[list[Op]] = []
    latest: dict[int, list[Op]] = {}
    for op in ops:
        episode = latest.get(op.cents)
        if episode is not None and op.day - episode[-1].day <= DUPLICATE_DAYS:
            episode.append(op)
            if len(episode) == 2:
                episodes.append(episode)
        else:
            latest[op.cents] = [op]
    repeats = sum(len(e) - 1 for e in episodes)
    return [e for e in episodes
            if e[0].cents >= DUPLICATE_MIN and today - e[-1].day <= RECENT_DAYS
            and len(e) <= DUPLICATE_MAX_COUNT and repeats - (len(e) - 1) < 2]


def _refunded(episode: list[Op], label: str, credits: dict[tuple[int, int], list[tuple[int, str]]]) -> bool:
    """Les débits en trop ont déjà été rendus : même compte, même montant, même commerçant."""
    first, name = episode[0], merchant_name(label)
    back = sum(day >= first.day and name in text for day, text in credits.get((first.account_id, first.cents), ()))
    return back >= len(episode) - 1


def _unusual(ops: list[Op], today: int, ignored: set[int]) -> list[tuple[Op, int]]:
    """(opération, montant habituel) des achats bien plus chers que d'habitude chez ce commerçant."""
    found = []
    seen: list[int] = []                                        # montants précédents, triés : médiane sans retrier
    for op in ops:
        if (len(seen) >= UNUSUAL_HISTORY and op.cents >= UNUSUAL_MIN and today - op.day <= RECENT_DAYS
                and op.id not in ignored):
            middle = len(seen) // 2
            usual = seen[middle] if len(seen) % 2 else (seen[middle - 1] + seen[middle]) / 2
            if op.cents >= UNUSUAL_FACTOR * usual:
                found.append((op, int(usual)))
        insort(seen, op.cents)
    return found


# --- Lecture ------------------------------------------------------------------------------------

def _load(conn: sqlite3.Connection, p: Period, account_ids: list[int] | None):
    """Débits et crédits par libellé (hors épargne), crédits par compte et montant (remboursements compris) et bornes
    des opérations connues de chaque compte."""
    where, params = scope_clause(p, account_ids, include_mirrors=True, real_dates=True)
    # « + » : SQLite cherche par date. Il choisirait sinon l'index des jambes miroir et lirait toute la table.
    where += " AND +t.mirror_of IS NULL"
    rows = conn.execute(
        f"""SELECT t.id, t.account_id, t.label_norm, t.op_date, t.amount_cents, t.category_id, ({EFFECTIVE_KIND})
            {ANALYSIS_FROM} WHERE {where} ORDER BY t.op_date, t.id""", params)
    debits: dict[str, list[Op]] = defaultdict(list)
    credits: dict[str, list[Op]] = defaultdict(list)
    returned: dict[tuple[int, int], list[tuple[int, str]]] = defaultdict(list)
    first: dict[int, int] = {}
    last: dict[int, int] = {}
    day_text, day = None, 0
    for tx_id, account_id, label, op_date, cents, category_id, kind in rows:
        if op_date != day_text:                                 # lignes triées par date
            day_text, day = op_date, date.fromisoformat(op_date).toordinal()
        first.setdefault(account_id, day)
        last[account_id] = day
        if kind == "savings":
            continue
        if cents < 0:
            debits[label].append(Op(tx_id, account_id, day, -cents, category_id))
        elif cents > 0:
            returned[account_id, cents].append((day, label))
            if kind != "expense":                               # un remboursement n'est pas un revenu
                credits[label].append(Op(tx_id, account_id, day, cents, category_id))
    return debits, credits, returned, {account_id: (day, last[account_id]) for account_id, day in first.items()}


def _accounts(conn: sqlite3.Connection, account_ids: list[int] | None, bounds, today: int) -> tuple[dict, dict]:
    """Nom affiché de chaque compte et dernier jour connu : dernière opération, dernier relevé ou dernière synchro."""
    clause, params = "a.kind = 'checking'", []
    if account_ids is not None:
        clause, params = f"a.id IN ({','.join('?' * len(account_ids))})", list(account_ids)
    names, covered = {}, {}
    for account_id, label, tail, statement, sync in conn.execute(
            f"""SELECT a.id, a.label, substr(a.number, -4),
                       (SELECT MAX(s.statement_date) FROM sections s WHERE s.account_id = a.id AND s.status = 'ok'),
                       (SELECT MAX(substr(e.last_sync_at, 1, 10)) FROM external_accounts e WHERE e.account_id = a.id)
                FROM accounts a WHERE {clause}""", params):
        names[account_id] = f"{label} ••{tail}"
        known = [date.fromisoformat(d).toordinal() for d in (statement, sync) if d]
        if account_id in bounds:
            known.append(bounds[account_id][1])
        if known:
            covered[account_id] = min(max(known), today)
    return names, covered


def _by_account(ops: list[Op]) -> list[list[Op]]:
    if all(op.account_id == ops[0].account_id for op in ops):
        return [ops]
    groups: dict[int, list[Op]] = defaultdict(list)
    for op in ops:
        groups[op.account_id].append(op)
    return list(groups.values())


def _name(label: str) -> str:
    name = merchant_name(label)
    return _TRANSFER_PREFIX.sub("", name) or name


def _search(name: str, raw_label: str) -> str:
    """Plus longue suite de mots du nom présente telle quelle dans le libellé d'origine : la normalisation retire des
    références au milieu des libellés, et l'onglet Transactions cherche dans l'original."""
    raw, words = raw_label.upper(), name[:SEARCH_MAX].split()
    for size in range(len(words), 0, -1):
        for i in range(len(words) - size + 1):
            text = " ".join(words[i:i + size])
            if text in raw:
                return text
    return name[:SEARCH_MAX]


# --- Résumé -------------------------------------------------------------------------------------

def _iso(day: int | None) -> date | None:
    return None if day is None else date.fromordinal(day)


def _totals(series: list[Series]) -> dict:
    running = [s for s in series if s.status != "ended"]
    return {"active": len(running), "late": sum(s.status == "late" for s in running),
            "monthly": sum(s.monthly for s in running), "yearly": sum(s.yearly for s in running)}


def summary(conn: sqlite3.Connection, account_ids: list[int] | None, today: date) -> dict:
    """Abonnements et charges, échéances des 30 prochains jours et alertes. Montants en centimes."""
    now = today.toordinal()
    start = _add_months(today, -WINDOW_MONTHS)
    debits, credits, returned, bounds = {}, {}, {}, {}
    names, covered = {}, {}
    if account_ids is None or account_ids:
        debits, credits, returned, bounds = _load(conn, Period(start - timedelta(days=WINDOW_MARGIN), today), account_ids)
        names, covered = _accounts(conn, account_ids, bounds, now)
    newest = max(covered.values(), default=now)
    closed = {account_id for account_id, day in covered.items() if newest - day > CLOSED_DAYS}
    categories = {cid: (name, parent) for cid, name, parent in conn.execute(
        "SELECT c.id, c.name, p.name FROM categories c LEFT JOIN categories p ON p.id = c.parent_id")}
    charge_ids = {cid for cid, (name, parent) in categories.items() if is_fixed_charge(name, parent)}

    series: list[Series] = []
    alerts: list[dict] = []
    for label, all_ops in debits.items():
        if len(all_ops) < 2 or _WITHDRAWAL.match(label):
            continue
        ignored: set[int] = set()                               # opérations déjà signalées autrement
        for ops in _by_account(all_ops):
            lenient = bool(_DEBIT_ORDER.search(label)) or ops[-1].category_id in charge_ids
            for s in _detect(ops, label, lenient) if len(ops) > 1 else ():
                _evaluate(s, covered[s.account_id], s.account_id in closed, now)
                series.append(s)
                raised = _increase(s, now)
                if raised:
                    ignored |= {o.op.id for o in s.occurrences if o.day >= raised[1].day}
                alerts += _series_alerts(s, raised, bounds[s.account_id][0], covered[s.account_id], now)
            for episode in _duplicates(ops, now):
                ignored |= {op.id for op in episode[1:]}
                if _refunded(episode, label, returned):
                    continue
                alerts.append(_alert("duplicate", "warn", label, episode[-1], episode[0].day, episode[-1].day,
                                     amount=episode[0].cents, count=len(episode),
                                     excess=episode[0].cents * (len(episode) - 1)))
        for op, usual in _unusual(all_ops, now, ignored):
            alerts.append(_alert("unusual", "warn", label, op, op.day, op.day, amount=op.cents, usual_amount=usual))

    income = []
    for label, all_ops in credits.items():
        for ops in _by_account(all_ops):
            # Un mois sur trois peut s'écarter : prime, treizième mois, absence.
            for s in _detect(ops, label, True, outliers=3) if len(ops) > 2 else ():
                if s.cadence.id == "monthly":
                    _evaluate(s, covered[s.account_id], s.account_id in closed, now)
                    income.append(s)

    details = _transactions(conn, {s.last.op.id for s in series + income} | {a["transaction"] for a in alerts})
    kinds = {id(s): "charge" if s.last.op.category_id in charge_ids else "subscription" for s in series}
    kinds |= {id(s): "income" for s in income}
    ids = {id(s): _hash(s.account_id, s.label, rank) for rank, s in enumerate(series + income)}
    listed = {"subscription": [], "charge": []}
    for s in sorted(series, key=lambda s: (-s.yearly, s.label, s.first.day)):
        listed[kinds[id(s)]].append(s)

    def item(s: Series) -> dict:
        name = _name(s.label)
        return {
            "id": ids[id(s)], "name": name, "label": s.label, "search": _search(name, details[s.last.op.id]["label"]),
            "category": categories.get(s.last.op.category_id, (None, None))[0], "category_id": s.last.op.category_id,
            "account_id": s.account_id, "account": names.get(s.account_id),
            "cadence": s.cadence.id, "variable": s.variable, "status": s.status,
            "last_amount": s.last.cents, "amount": s.amount, "monthly": s.monthly, "yearly": s.yearly,
            "first_date": _iso(s.first.day), "last_date": _iso(s.last.day), "next_date": _iso(s.next),
            "count": len(s.occurrences),
            "history": [{"date": _iso(o.day), "amount": o.cents} for o in s.occurrences[-HISTORY:]],
        }

    until, month_end = now + UPCOMING_DAYS, _add_months(today.replace(day=1), 1).toordinal() - 1

    def upcoming(candidates: list[Series]) -> dict:
        items = []
        for s in candidates:
            if s.status != "active":
                continue
            steps = s.skip                 # depuis les vrais prélèvements : le 28/02 d'un loyer du 30 ne le décale pas
            while (day := _due(s.occurrences, s.cadence, steps)) <= until:
                items.append({"id": ids[id(s)], "name": _name(s.label), "date": _iso(day), "days": day - now,
                              "overdue": day < now, "amount": s.amount, "variable": s.variable,
                              "cadence": s.cadence.id, "kind": kinds[id(s)]})
                steps += 1
        items.sort(key=lambda u: (u["date"], -u["amount"], u["name"]))
        return {"items": items, "total": sum(u["amount"] for u in items),
                "month_total": sum(u["amount"] for u in items if u["days"] <= month_end - now)}

    for a in alerts:
        transaction = details[a["transaction"]]
        a["transaction"] = {k: transaction[k] for k in ("id", "op_date", "label", "amount")}
        a["search"] = _search(a["name"], transaction["label"])
        a["account"] = names.get(transaction["account_id"])
        a["id"] = f"{a['type']}-{a['id'] or _hash(transaction['tx_key'])}"
    alerts.sort(key=lambda a: a["date"], reverse=True)
    alerts.sort(key=lambda a: a["level"] != "warn")
    running = {s.account_id for s in series if s.status != "ended"}
    return {
        "today": today, "period": {"start": start, "end": today},
        # Jusqu'où chaque compte est connu : au-delà, ses échéances passées sont supposées prélevées.
        "coverage": [{"account": names[a], "until": _iso(covered[a])} for a in sorted(running, key=covered.get)],
        "totals": {"subscriptions": _totals(listed["subscription"]), "charges": _totals(listed["charge"])},
        "subscriptions": [item(s) for s in listed["subscription"]],
        "charges": [item(s) for s in listed["charge"]],
        "upcoming": {"until": _iso(until), "month_end": _iso(month_end), **upcoming(series),
                     "income": upcoming(income)},
        "alerts": alerts,
    }


_TITLES = {
    "price_increase": "Hausse de tarif",
    "duplicate": "Débit en double probable",
    "unusual": "Montant inhabituel",
    "new": "Nouveau prélèvement régulier",
    "missing": "Non prélevé comme prévu",
}


def _alert(kind: str, level: str, label: str, op: Op, start: int, end: int, key: str | None = None, **amounts) -> dict:
    """Alerte ; `key` l'identifie d'une visite à l'autre (à défaut, l'identité de l'opération). Aucun montant dans le
    titre : l'interface doit pouvoir les masquer."""
    name = _name(label)
    return {"id": key, "type": kind, "level": level, "title": f"{_TITLES[kind]}\xa0: {name}", "name": name,
            "date": _iso(end if kind == "duplicate" else op.day), "from": _iso(start), "to": _iso(end),
            "transaction": op.id, **amounts}


def _series_alerts(s: Series, raised, account_first: int, covered: int, today: int) -> list[dict]:
    found = []
    if raised:
        old, now = raised
        previous = max(o.day for o in s.occurrences if o.day < now.day)
        found.append(_alert("price_increase", "warn", s.label, now.op, previous, s.last.day,
                            _hash(s.account_id, s.label, now.day, now.cents), old_amount=old, new_amount=now.cents,
                            extra_yearly=(now.cents - old) * s.cadence.per_year, cadence=s.cadence.id))
    # Nouveau : seulement si le compte était déjà suivi assez longtemps avant pour l'affirmer.
    if (s.status == "active" and today - s.first.day < NEW_DAYS
            and s.first.day - account_first > s.cadence.loose[1]):
        found.append(_alert("new", "info", s.label, s.first.op, s.first.day, s.last.day,
                            _hash(s.account_id, s.label, s.first.day, s.first.cents), amount=s.amount,
                            monthly=s.monthly, yearly=s.yearly, cadence=s.cadence.id))
    if s.status == "late":
        found.append(_alert("missing", "info", s.label, s.last.op, s.last.day, today,
                            _hash(s.account_id, s.label, s.due, s.last.cents), amount=s.amount,
                            expected_date=_iso(s.due), last_date=_iso(s.last.day), days_late=covered - s.due,
                            cadence=s.cadence.id))
    return found


def _transactions(conn: sqlite3.Connection, ids: set[int]) -> dict[int, dict]:
    if not ids:
        return {}
    rows = conn.execute(f"SELECT id, op_date, label, amount_cents, account_id, tx_key FROM transactions "
                        f"WHERE id IN ({','.join('?' * len(ids))})", sorted(ids))
    return {row[0]: dict(zip(("id", "op_date", "label", "amount", "account_id", "tx_key"), row, strict=True))
            for row in rows}
