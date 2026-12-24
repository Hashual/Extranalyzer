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


def _amounts(conn: sqlite3.Connection, snapshot_id: int) -> dict[str, dict[bool, Decimal]]:
    """Quantité de chaque actif du relevé, selon qu'il est placé (True) ou disponible (False)."""
    amounts: dict[str, dict[bool, Decimal]] = defaultdict(lambda: defaultdict(Decimal))
    for kind, mint, amount in conn.execute("SELECT kind, mint, amount FROM wallet_positions WHERE snapshot_id = ? "
                                           "AND mint IS NOT NULL", (snapshot_id,)):
        amounts[mint][kind == "stake"] += Decimal(amount)
    return amounts


def double_counted(conn: sqlite3.Connection, wallet_id: int) -> dict[int, dict[int, int]]:
    """Positions à ignorer dans les relevés d'avant FIXED_AT : id du relevé -> {id de la position: valeur en centimes}.

    Rien dans un ancien relevé ne distingue un doublon d'un actif réellement réparti entre disponible et placé. La preuve
    vient des deux relevés qui encadrent le correctif : si la quantité placée d'avant égale la quantité totale d'après, la
    part disponible y était déjà comprise. Sans ces deux relevés, ou sans cette égalité, rien n'est ignoré."""
    def reading(condition: str, order: str) -> int | None:
        row = conn.execute("SELECT s.id FROM wallet_snapshots s JOIN wallets w ON w.id = s.wallet_id "
                           f"WHERE w.id = ? AND w.provider = 'kraken' AND s.status = 'ok' AND s.taken_at {condition} ? "
                           f"ORDER BY s.taken_at {order}, s.id {order} LIMIT 1", (wallet_id, FIXED_AT)).fetchone()
        return None if row is None else row[0]

    last_old, first_new = reading("<", "DESC"), reading(">=", "ASC")
    if last_old is None or first_new is None:
        return {}
    after = {mint: sum(sides.values()) for mint, sides in _amounts(conn, first_new).items()}
    twice = [mint for mint, sides in _amounts(conn, last_old).items()
             if len(sides) == 2 and mint in after and abs(sides[True] - after[mint]) <= after[mint] * TOLERANCE]
    found: dict[int, dict[int, int]] = defaultdict(dict)
    for mint in twice:
        for snapshot_id, position_id, cents in conn.execute(
                "SELECT p.snapshot_id, p.id, p.value_eur_cents FROM wallet_positions p "
                "JOIN wallet_snapshots s ON s.id = p.snapshot_id "
                "WHERE s.wallet_id = ? AND s.taken_at < ? AND p.mint = ? AND p.kind != 'stake' AND EXISTS "
                "(SELECT 1 FROM wallet_positions q WHERE q.snapshot_id = p.snapshot_id AND q.mint = p.mint "
                "AND q.kind = 'stake')", (wallet_id, FIXED_AT, mint)):
            found[snapshot_id][position_id] = cents or 0
    return dict(found)
