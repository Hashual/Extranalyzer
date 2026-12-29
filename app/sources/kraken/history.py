"""Anciens relevés Kraken : placements Earn comptés deux fois.

Jusqu'à FIXED_AT, l'Earn flexible était enregistré deux fois : dans le solde disponible (où Kraken laisse les fonds) et dans
les fonds placés. Les relevés restent en base tels quels ; ce module dit quelles positions ignorer à la lecture, pour que
la courbe, la variation et la valeur d'une période passée soient justes. Aucune écriture.
"""
import sqlite3
from collections import defaultdict
from decimal import Decimal

FIXED_AT = "2026-12-06T22:13:47+00:00"       # correctif de read_account (commit 65b09ed)
TOLERANCE = Decimal("0.001")                 # récompenses reçues entre les deux relevés comparés

_Sides = tuple[Decimal, Decimal]             # quantités (placée, disponible) d'un actif
_NONE: _Sides = (Decimal(0), Decimal(0))


def _amounts(conn: sqlite3.Connection, snapshot_id: int) -> dict[str, _Sides]:
    """Quantités (placée, disponible) de chaque actif du relevé."""
    amounts: dict[str, _Sides] = {}
    for kind, mint, amount in conn.execute("SELECT kind, mint, amount FROM wallet_positions WHERE snapshot_id = ? "
                                           "AND mint IS NOT NULL", (snapshot_id,)):
        placed, available = amounts.get(mint, _NONE)
        amounts[mint] = ((placed + Decimal(amount), available) if kind == "stake"
                         else (placed, available + Decimal(amount)))
    return amounts


def _close(a: Decimal, b: Decimal, placed: Decimal) -> bool:
    return abs(a - b) <= placed * TOLERANCE


def _merged(before: _Sides, now: _Sides) -> bool:
    """La part disponible, inchangée, vient d'être ajoutée à la quantité placée : elle n'y était pas avant."""
    return _close(now[1], before[1], now[0]) and _close(now[0] - before[0], now[1], now[0])


def _bought_twice(before: _Sides, now: _Sides) -> bool:
    """Un même achat fait monter d'autant la quantité placée et la part disponible."""
    bought = now[1] - before[1]
    return bought > now[0] * TOLERANCE and _close(now[0] - before[0], bought, now[0])


def _double_readings(sides: list[_Sides], after: Decimal | None) -> set[int]:
    """Rangs des anciens relevés où la part disponible de l'actif est déjà comprise dans la quantité placée."""
    both = [placed > 0 and available > 0 for placed, available in sides]
    found: set[int] = set()

    def backwards(start: int) -> None:
        for i in range(start, -1, -1):
            if both[i]:
                found.add(i)
                if i and _merged(sides[i - 1], sides[i]):
                    break

    if both[-1] and after is not None and _close(sides[-1][0], after, after):
        backwards(len(sides) - 1)
    for start in range(1, len(sides)):
        if both[start] and _bought_twice(sides[start - 1], sides[start]):
            backwards(start)
            for i in range(start + 1, len(sides)):
                if not both[i] or not _close(sides[i][1], sides[start][1], sides[i][0]):
                    break
                found.add(i)
    return found


def double_counted(conn: sqlite3.Connection, wallet_id: int) -> dict[int, dict[int, int]]:
    """Positions à ignorer dans les relevés d'avant FIXED_AT : id du relevé -> {id de la position: valeur en centimes}.

    Rien dans un ancien relevé ne distingue un doublon d'un actif réellement réparti entre disponible et placé. La preuve
    vient de la comparaison de deux relevés :
    - ceux qui encadrent le correctif : la quantité placée d'avant égale la quantité totale d'après, donc la part
      disponible y était déjà comprise (jusqu'au relevé où elle y est entrée) ;
    - ceux qui encadrent un achat : il fait monter d'autant la quantité placée et la part disponible. Kraken plaçant tout
      le solde disponible d'un actif ou rien, le doublon vaut pour toute cette part, avant l'achat comme après, tant
      qu'elle ne change plus.
    Sans relevé d'après le correctif, ou sans l'une de ces égalités, rien n'est ignoré."""
    rows = conn.execute("SELECT s.id, s.taken_at < ? FROM wallet_snapshots s JOIN wallets w ON w.id = s.wallet_id "
                        "WHERE w.id = ? AND w.provider = 'kraken' AND s.status = 'ok' ORDER BY s.taken_at, s.id",
                        (FIXED_AT, wallet_id)).fetchall()
    old, new = [i for i, is_old in rows if is_old], [i for i, is_old in rows if not is_old]
    if not old or not new:
        return {}
    readings = [_amounts(conn, snapshot_id) for snapshot_id in old]
    after = {mint: sum(sides) for mint, sides in _amounts(conn, new[0]).items()}
    found: dict[int, dict[int, int]] = defaultdict(dict)
    for mint in {mint for reading in readings for mint in reading}:
        for i in _double_readings([reading.get(mint, _NONE) for reading in readings], after.get(mint)):
            for position_id, cents in conn.execute("SELECT id, value_eur_cents FROM wallet_positions WHERE snapshot_id = ? "
                                                   "AND mint = ? AND kind != 'stake'", (old[i], mint)):
                found[old[i]][position_id] = cents or 0
    return dict(found)
