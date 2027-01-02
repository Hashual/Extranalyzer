import sqlite3

from app.analytics.periods import Period
from app.analytics.totals import ANALYSIS_FROM, EFFECTIVE_KIND, scope_clause
from app.importer.amounts import from_cents

_MIN_MONTHS = 3
# Débits par mois au plus, en moyenne : deux lignes de téléphone du même opérateur passent, pas un supermarché dont le
# total se ressemble trois mois de suite.
_MAX_DEBITS_PER_MONTH = 2
_NEW_PRICE_MONTHS = _MIN_MONTHS - 1     # au-delà, un nouveau prix forme sa propre fenêtre stable, ou n'en est pas un


def _ordinal(month: str) -> int:
    return int(month[:4]) * 12 + int(month[5:]) - 1


def _stable(months: list[tuple[str, int]]) -> bool:
    amounts = [c for _, c in months]
    n, total = len(amounts), sum(amounts)
    # |a - total/n| <= 10 % de total/n, en entiers : 10 * |a*n - total| <= total
    return all(10 * abs(a * n - total) <= total for a in amounts)


def _best_window(runs: list[list[tuple[str, int]]]) -> tuple[list, list] | None:
    """Plus longue fenêtre (>=3 mois consécutifs) stable à ±10 %, et les mois qui la suivent dans sa séquence.

    Une fenêtre qui va jusqu'au dernier mois connu l'emporte sur toute autre : c'est le prix actuel, même s'il est
    plus récent que l'ancien. À défaut la plus longue ; à taille égale, la plus récente."""
    last = runs[-1]
    for size in range(len(last), _MIN_MONTHS - 1, -1):
        if _stable(last[-size:]):
            return last[-size:], []
    for size in range(max(map(len, runs)), _MIN_MONTHS - 1, -1):
        for run in reversed(runs):
            for i in range(len(run) - size, -1, -1):
                if _stable(run[i : i + size]):
                    return run[i : i + size], run[i + size :]
    return None


def _average(months: list[tuple[str, int]]) -> int:
    total, n = sum(c for _, c in months), len(months)
    return (2 * total + n) // (2 * n)       # arrondi au centime, sans flottant


def _fixed_price(months: list[tuple[str, int]]) -> bool:
    """Prix fixe (abonnement) : le montant ne change que rarement d'un mois à l'autre, contrairement à une facture."""
    return sum(a != b for (_, a), (_, b) in zip(months, months[1:])) <= len(months) // 3


def _price(months: list[tuple[str, int]]) -> int:
    """Une hausse modérée laisse deux prix dans une même fenêtre : à prix fixe, seul le dernier montant est actuel."""
    return months[-1][1] if _fixed_price(months) else _average(months)


def _current(window: list[tuple[str, int]], after: list[tuple[str, int]]) -> tuple[str, int]:
    """Dernier mois et montant actuel (centimes) d'une dépense, d'après sa fenêtre stable et les mois qui la suivent :
    un ou deux mois à un même autre prix annoncent un nouveau tarif, pas la fin de la dépense."""
    usual = _price(window)
    if not after or len(after) > _NEW_PRICE_MONTHS or not _stable(after):
        return window[-1][0], usual
    month, cents = after[-1]
    # Un mois isolé ne prouve rien si le montant varie d'habitude, s'il est plus bas (mois pas fini, débits à venir)
    # ou de plus du double (régularisation).
    if len(after) == 1 and not (_fixed_price(window) and usual <= cents <= 2 * usual):
        return month, usual
    return month, _price(after)


def recurring(
    conn: sqlite3.Connection, p: Period, account_ids: list[int] | None
) -> list[dict]:
    """Débits (hors épargne) d'un même libellé stables à ±10 % pendant au moins trois mois consécutifs, commerces
    fréquentés plusieurs fois par mois exclus.

    `avg_amount` et `months` décrivent la fenêtre stable ; `current_amount` et `last_month`, le prix actuel et le
    dernier mois de la dépense, qui en diffèrent après un changement de tarif."""
    if account_ids is not None and not account_ids:
        return []
    where, params = scope_clause(p, account_ids)
    sql = f"""
        SELECT t.label_norm, substr(t.budget_date, 1, 7), -SUM(t.amount_cents), COUNT(*)
        {ANALYSIS_FROM}
        WHERE {where} AND t.amount_cents < 0
          AND ({EFFECTIVE_KIND}) IS NOT 'savings'
    """
    sql += " GROUP BY 1, 2 ORDER BY 1, 2"

    by_label: dict[str, list[tuple[str, int]]] = {}
    debits: dict[tuple[str, str], int] = {}
    for label, month, cents, count in conn.execute(sql, params):
        by_label.setdefault(label, []).append((month, cents))
        debits[label, month] = count

    found = []
    for label, months in by_label.items():
        # Découpe en séquences de mois calendaires consécutifs.
        runs, run = [], [months[0]]
        for m in months[1:]:
            if _ordinal(m[0]) == _ordinal(run[-1][0]) + 1:
                run.append(m)
            else:
                runs.append(run)
                run = [m]
        runs.append(run)
        best = _best_window(runs)
        if best and sum(debits[label, m] for m, _ in best[0]) <= _MAX_DEBITS_PER_MONTH * len(best[0]):
            window, after = best
            last_month, current = _current(window, after)
            found.append({"label_norm": label, "avg_amount": from_cents(_average(window)),
                          "months": [m for m, _ in window],
                          "current_amount": from_cents(current), "last_month": last_month})
    found.sort(key=lambda r: (-r["avg_amount"], r["label_norm"]))
    return found
