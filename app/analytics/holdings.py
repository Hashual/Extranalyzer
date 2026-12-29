"""Avoirs d'épargne : livrets (relevé PDF puis opérations de l'API), portefeuilles crypto et comptes boursiers
(relevés du jour).

Montants en centimes ; une valeur inconnue vaut None, jamais 0. Aucune écriture en base."""
import sqlite3
from bisect import bisect_right
from datetime import date, timedelta
from itertools import accumulate

from app.analytics import kraken_costs
from app.analytics.periods import Period
from app.classify.savings_target import savings_category_for_account
from app.sources.kraken.history import double_counted
from app.sources.solana.holdings import SOL_MINT
from app.sources.solana.wallets import END_OF_DAY, hidden_mints

MAX_DAILY_POINTS = 400
ASSET_SLICES = 6            # au-delà : les plus petites parts regroupées en « Autres »
MARKET_PROVIDERS = frozenset({"traderepublic"})     # portefeuilles « Bourse » ; tous les autres sont de la crypto
MARKET_SLICE = "Bourse"                             # part unique de la Bourse dans la répartition par actif
OPERATIONS_MAX = 200                                # versements listés sur la page d'un placement


def _unsynced_livrets(conn: sqlite3.Connection) -> list[int]:
    """Comptes d'épargne qu'aucune synchro bancaire ne suit."""
    return [i for (i,) in conn.execute(
        "SELECT a.id FROM accounts a WHERE a.kind = 'savings' AND NOT EXISTS "
        "(SELECT 1 FROM external_accounts e WHERE e.account_id = a.id AND e.ignored = 0) ORDER BY a.id")]


class _Ledger:
    """Solde d'un livret jour par jour.

    - **Relevés PDF** `ok` : leur clôture fait foi jusqu'au dernier relevé.
    - **Ancre plus récente** que le dernier relevé, la plus récente des deux :
      - le solde annoncé par la banque à la dernière synchro Enable Banking (compte rattaché, non ignoré) ;
      - le solde saisi à la main (`balance_overrides`), qui l'emporte à date égale.
      Elle corrige un trou d'historique. Les jours entre le dernier relevé et l'ancre sont remontés depuis elle
      (solde − opérations postérieures au jour).
    - **Livret non synchronisé** (aucun compte Enable Banking rattaché) : les virements du compte courant classés dans
      sa sous-catégorie d'épargne, postérieurs au dernier relevé et non appariés, comptent comme ses opérations (signe
      inversé). Les intérêts n'apparaissent qu'au relevé suivant ou à une saisie. Si un autre livret non synchronisé
      partage cette sous-catégorie, rien ne dit auquel va le virement : chacun s'en tient à son relevé.
    """

    def __init__(self, conn: sqlite3.Connection, account_id: int):
        sections = conn.execute("SELECT statement_date, closing_cents FROM sections WHERE account_id = ? "
                                "AND status = 'ok' AND closing_cents IS NOT NULL "
                                "ORDER BY statement_date, id", (account_id,)).fetchall()
        self._section_days = [d for d, _ in sections]
        self._closings = [c for _, c in sections]
        last_statement = self._section_days[-1] if self._section_days else None
        ops = conn.execute("SELECT op_date, amount_cents FROM transactions WHERE account_id = ?",
                           (account_id,)).fetchall()
        self._inferred_days: list[str] = []
        unsynced = _unsynced_livrets(conn)
        if account_id in unsynced:
            category = savings_category_for_account(conn, account_id, create=False)
            if category is not None and not any(savings_category_for_account(conn, other, create=False) == category
                                                for other in unsynced if other != account_id):
                inferred = conn.execute(
                    "SELECT t.op_date, -t.amount_cents FROM transactions t JOIN accounts a ON a.id = t.account_id "
                    "WHERE t.category_id = ? AND a.kind = 'checking' "
                    "AND t.account_id != ? AND t.mirror_of IS NULL AND t.op_date > ? "
                    "AND NOT EXISTS (SELECT 1 FROM transactions m WHERE m.mirror_of = t.id)",
                    (category, account_id, last_statement or "")).fetchall()
                ops += inferred
                self._inferred_days = sorted(d for d, _ in inferred)
        ops.sort(key=lambda o: o[0])
        self._op_days = [d for d, _ in ops]
        self._cumulative = [0, *accumulate(a for _, a in ops)]
        bank = conn.execute("SELECT balance_date, balance_cents FROM external_accounts WHERE account_id = ? "
                            "AND ignored = 0 AND balance_cents IS NOT NULL AND balance_date IS NOT NULL "
                            "ORDER BY balance_date DESC, id DESC LIMIT 1", (account_id,)).fetchone()
        manual = conn.execute("SELECT day, cents FROM balance_overrides WHERE account_id = ?",
                              (account_id,)).fetchone()
        anchors = []
        if bank is not None and (last_statement is None or bank[0] > last_statement):
            anchors.append((bank[0], 0, bank[1], "bank"))
        if manual is not None and (last_statement is None or manual[0] >= last_statement):
            anchors.append((manual[0], 1, manual[1], "manual"))        # à date égale, la saisie l'emporte
        best = max(anchors) if anchors else None
        self._anchor = None if best is None else (best[0], best[2], best[3])

    def _ops_through(self, day_iso: str) -> int:
        return self._cumulative[bisect_right(self._op_days, day_iso)]

    def _uses_anchor(self, iso: str, i: int) -> bool:
        if self._anchor is None or i != len(self._section_days) - 1:
            return False
        return i < 0 or iso > self._section_days[i] or (iso == self._section_days[i] and self._anchor[0] == iso)

    def value(self, day: date) -> int | None:
        iso = day.isoformat()
        i = bisect_right(self._section_days, iso) - 1
        if self._uses_anchor(iso, i):
            anchor_day, anchor_cents, _ = self._anchor
            if i < 0 and iso < min(anchor_day, self._op_days[0] if self._op_days else anchor_day):
                return None          # sans relevé PDF : rien de connu avant la première opération ou l'ancre
            return anchor_cents + self._ops_through(iso) - self._ops_through(anchor_day)
        if i < 0:
            return None
        return self._closings[i] + self._ops_through(iso) - self._ops_through(self._section_days[i])

    def source(self, day: date) -> str | None:
        """Origine du solde au jour : 'bank', 'manual', 'estimated' (relevé + virements déduits) ou 'statement'."""
        iso = day.isoformat()
        i = bisect_right(self._section_days, iso) - 1
        if self._uses_anchor(iso, i):
            return self._anchor[2] if self.value(day) is not None else None
        if i < 0:
            return None
        start = self._section_days[i]
        j = bisect_right(self._inferred_days, start)
        return "estimated" if j < len(self._inferred_days) and self._inferred_days[j] <= iso else "statement"

    def as_of(self, day: date) -> date | None:
        """Date du solde de référence utilisé au jour (relevé, synchro ou saisie)."""
        iso = day.isoformat()
        i = bisect_right(self._section_days, iso) - 1
        if self._uses_anchor(iso, i):
            return date.fromisoformat(self._anchor[0])
        return None if i < 0 else date.fromisoformat(self._section_days[i])


def set_manual_balance(conn: sqlite3.Connection, account_id: int, day: date, cents: int, now: str) -> None:
    """Solde d'un livret saisi à la main (remplace la saisie précédente). Ne valide pas."""
    conn.execute("INSERT INTO balance_overrides(account_id, day, cents, created_at) VALUES (?, ?, ?, ?) "
                 "ON CONFLICT(account_id) DO UPDATE SET day = excluded.day, cents = excluded.cents, "
                 "created_at = excluded.created_at", (account_id, day.isoformat(), cents, now))


def clear_manual_balance(conn: sqlite3.Connection, account_id: int) -> None:
    conn.execute("DELETE FROM balance_overrides WHERE account_id = ?", (account_id,))


class _Snapshots:
    """Valeur d'un portefeuille jour par jour : dernier relevé `ok` pris au plus tard à la fin du jour (UTC), sans les
    positions comptées deux fois par d'anciens relevés (`ignored`)."""

    def __init__(self, conn: sqlite3.Connection, wallet_id: int):
        rows = conn.execute("SELECT taken_at, total_eur_cents, id, unpriced_count FROM wallet_snapshots "
                            "WHERE wallet_id = ? AND status = 'ok' AND total_eur_cents IS NOT NULL "
                            "ORDER BY taken_at, id", (wallet_id,)).fetchall()
        twice = double_counted(conn, wallet_id)
        self.ignored = frozenset(i for positions in twice.values() for i in positions)
        self._taken = [r[0] for r in rows]
        self._rows = [(t, cents - sum(twice.get(i, {}).values()), i, unpriced) for t, cents, i, unpriced in rows]
        self._visible: dict[int, int] = {}

    def at(self, day: date) -> tuple[int, int, int] | None:
        """(valeur, id du relevé, positions sans prix), ou None sans relevé."""
        i = bisect_right(self._taken, day.isoformat() + END_OF_DAY) - 1
        return None if i < 0 else (self._rows[i][1], self._rows[i][2], self._rows[i][3])

    def taken_at(self, day: date) -> str | None:
        """Instant du relevé qui donne la valeur au jour."""
        i = bisect_right(self._taken, day.isoformat() + END_OF_DAY) - 1
        return None if i < 0 else self._taken[i]

    def first_day(self) -> date | None:
        return date.fromisoformat(self._taken[0][:10]) if self._taken else None

    def value(self, day: date) -> int | None:
        found = self.at(day)
        return None if found is None else found[0]

    def visible_at(self, conn: sqlite3.Connection, day: date,
                   hidden: frozenset[str]) -> tuple[int, int, int] | None:
        """Comme `at`, recalculé depuis les positions du relevé hors jetons masqués aujourd'hui (même règle que
        wallets._positions). Sans aucune position enregistrée, on garde le total stocké."""
        found = self.at(day)
        if found is None:
            return None
        rows = conn.execute("SELECT id, kind, mint, value_eur_cents FROM wallet_positions WHERE snapshot_id = ?",
                            (found[1],)).fetchall()
        if not rows:
            return found
        visible = [cents for i, kind, mint, cents in rows
                   if not (kind == "token" and mint in hidden) and i not in self.ignored]
        return sum(c for c in visible if c is not None), found[1], sum(1 for c in visible if c is None)

    def visible_value(self, conn: sqlite3.Connection, day: date, hidden: frozenset[str]) -> int | None:
        """Valeur au jour hors jetons masqués ; un même relevé sert plusieurs jours, il n'est relu qu'une fois."""
        found = self.at(day)
        if found is None or not hidden:
            return None if found is None else found[0]
        if found[1] not in self._visible:
            self._visible[found[1]] = self.visible_at(conn, day, hidden)[0]
        return self._visible[found[1]]


def savings_balance(conn: sqlite3.Connection, account_id: int, day: date) -> int | None:
    return _Ledger(conn, account_id).value(day)


def wallet_value(conn: sqlite3.Connection, wallet_id: int, day: date) -> int | None:
    return _Snapshots(conn, wallet_id).value(day)


def _wallet_ids(conn: sqlite3.Connection, market: bool) -> list[int]:
    """Portefeuilles boursiers (market=True) ou crypto, par id croissant."""
    return [i for i, provider in conn.execute("SELECT id, provider FROM wallets ORDER BY id")
            if (provider in MARKET_PROVIDERS) == market]


def _tracked_since(conn: sqlite3.Connection, market: bool) -> date | None:
    ids = _wallet_ids(conn, market)
    if not ids:
        return None
    first = conn.execute("SELECT MIN(taken_at) FROM wallet_snapshots WHERE status = 'ok' "
                         f"AND total_eur_cents IS NOT NULL AND wallet_id IN ({','.join('?' * len(ids))})",
                         ids).fetchone()[0]
    return None if first is None else date.fromisoformat(first[:10])


def crypto_tracked_since(conn: sqlite3.Connection) -> date | None:
    """Jour (UTC) du premier relevé crypto `ok` : avant, l'absence de valeur ne signifie pas zéro."""
    return _tracked_since(conn, market=False)


def market_tracked_since(conn: sqlite3.Connection) -> date | None:
    """Jour (UTC) du premier relevé boursier `ok` (MARKET_PROVIDERS), même règle que crypto_tracked_since."""
    return _tracked_since(conn, market=True)


def _sum_known(values: list[int | None]) -> int | None:
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def _sample_days(start: date, end: date) -> list[date]:
    n = (end - start).days + 1
    if n <= 0:
        return []
    if n <= MAX_DAILY_POINTS:
        return [start + timedelta(days=i) for i in range(n)]
    days = []
    day = end
    while day >= start:                     # un point par semaine, le dernier tombe sur la fin
        days.append(day)
        day -= timedelta(days=7)
    return days[::-1]


def series(conn: sqlite3.Connection, start: date, end: date) -> list[dict]:
    ledgers = [_Ledger(conn, i) for (i,) in conn.execute("SELECT id FROM accounts WHERE kind = 'savings' ORDER BY id")]
    lines = {}                  # clé du point → (relevés de ses portefeuilles, début de son suivi)
    for key, market in (("crypto", False), ("market", True)):
        lines[key] = ([_Snapshots(conn, i) for i in _wallet_ids(conn, market)], _tracked_since(conn, market))
    hidden = {"crypto": hidden_mints(conn), "market": frozenset()}
    points = []
    for day in _sample_days(start, end):
        point = {"date": day, "savings": _sum_known([ledger.value(day) for ledger in ledgers])}
        for key, (snapshots, since) in lines.items():
            point[key] = None if since is None or day < since else _sum_known(
                [s.visible_value(conn, day, hidden[key]) for s in snapshots])
        points.append(point)
    return points


def _is_sol(mint: str | None) -> bool:
    """Position de staking en SOL : compte Stake Solana (sans mint) ou SOL placé sur Kraken (mint du SOL)."""
    return mint is None or mint == SOL_MINT


def _short(mint: str) -> str:
    return mint if len(mint) <= 9 else f"{mint[:4]}…{mint[-4:]}"


def _group_slices(parts: dict[str, int]) -> list[dict]:
    ranked = sorted(parts.items(), key=lambda kv: -kv[1])
    kept = [{"name": n, "value": v} for n, v in ranked[:ASSET_SLICES]]
    if len(ranked) > ASSET_SLICES:
        kept.append({"name": "Autres", "value": sum(v for _, v in ranked[ASSET_SLICES:])})
    return kept


SOL_KEY = "SOL"             # SOL disponible et SOL en staking : un seul actif dans la répartition des cryptos
ASSET_KEY_MAX = 64
GROUP_NAME_MAX = 40
GROUP_PREFIX = "group:"     # clé d'un groupe dans crypto_categories


def _crypto_assets(conn: sqlite3.Connection, snapshot_ids: list[int], hidden: frozenset[str],
                   ignored: frozenset[int]) -> dict[str, dict]:
    """Actifs des relevés retenus, additionnés tous portefeuilles confondus : clé → {name, value}.

    Clé : SOL_KEY pour le SOL (disponible ou en staking), l'adresse du jeton (mint) sinon ; pour Kraken, l'adresse
    Solana de la même crypto quand elle est connue, sinon son symbole (voir app.sources.kraken.holdings)."""
    assets: dict[str, dict] = {}
    for snapshot_id in snapshot_ids:
        for i, kind, mint, symbol, cents in conn.execute(
                "SELECT id, kind, mint, symbol, value_eur_cents FROM wallet_positions WHERE snapshot_id = ?",
                (snapshot_id,)):
            if cents is None or i in ignored or (kind == "token" and mint in hidden):
                continue
            if kind == "sol" or (kind == "stake" and _is_sol(mint)):
                key, name = SOL_KEY, "SOL"
            else:
                key = mint or "?"
                name = symbol or (_short(mint) if mint else "Jeton inconnu")
            entry = assets.setdefault(key, {"name": name, "value": 0})
            entry["value"] += cents
    return assets


def crypto_categories(conn: sqlite3.Connection, snapshot_ids: list[int], hidden: frozenset[str],
                      ignored: frozenset[int] = frozenset()) -> list[dict]:
    """Répartition des cryptos par catégorie : un actif seul, ou un groupe que l'utilisateur a formé (« Altcoins »,
    ou une fusion comme WBTC + BTC sous « BTC »). La clé d'un groupe est GROUP_PREFIX + son nom : elle ne se
    confond jamais avec un actif nommé pareil (le BTC de Kraken a pour clé « BTC »)."""
    assets = _crypto_assets(conn, snapshot_ids, hidden, ignored)
    groups = dict(conn.execute("SELECT asset_key, group_name FROM crypto_groups"))
    categories: dict[str, dict] = {}
    for key, asset in assets.items():
        group = groups.get(key)
        if group is None:
            categories[key] = {"key": key, "name": asset["name"], "group": False, "value": asset["value"],
                               "members": []}
            continue
        gkey = GROUP_PREFIX + group
        entry = categories.setdefault(gkey, {"key": gkey, "name": group, "group": True, "value": 0, "members": []})
        entry["value"] += asset["value"]
        entry["members"].append({"key": key, "name": asset["name"], "value": asset["value"]})
    result = []
    for entry in categories.values():
        entry["members"].sort(key=lambda m: (-m["value"], m["name"]))
        result.append(entry)
    result.sort(key=lambda c: (-c["value"], c["name"]))
    return result


def set_crypto_group(conn: sqlite3.Connection, asset_key: str, group: str | None) -> None:
    """Range un actif dans un groupe, ou l'en retire (group=None) : un groupe réduit à un seul membre est alors
    dissous (« Retirer » WBTC de « BTC (2) » rend BTC seul). Ne valide pas."""
    if group is None:
        row = conn.execute("SELECT group_name FROM crypto_groups WHERE asset_key = ?", (asset_key,)).fetchone()
        conn.execute("DELETE FROM crypto_groups WHERE asset_key = ?", (asset_key,))
        if row is not None:
            conn.execute("DELETE FROM crypto_groups WHERE group_name = ? AND "
                         "(SELECT COUNT(*) FROM crypto_groups WHERE group_name = ?) = 1", (row[0], row[0]))
    else:
        conn.execute("INSERT INTO crypto_groups(asset_key, group_name) VALUES (?, ?) "
                     "ON CONFLICT(asset_key) DO UPDATE SET group_name = excluded.group_name", (asset_key, group))


def merge_crypto(conn: sqlite3.Connection, source: str, target: str, name: str) -> str:
    """Fusionne la catégorie `source` dans `target` (clés de crypto_categories : actif ou GROUP_PREFIX + groupe).

    Le groupe d'arrivée est celui de la cible : le groupe lui-même, celui où l'actif est déjà rangé, sinon un groupe
    nommé `name` où la cible entre aussi. Une source groupe y verse tous ses membres. Renvoie le nom du groupe.
    Ne valide pas ; ValueError si source et cible sont la même catégorie."""
    if source == target:
        raise ValueError("une crypto ne peut pas fusionner avec elle-même")
    if target.startswith(GROUP_PREFIX):
        group = target[len(GROUP_PREFIX):]
    else:
        row = conn.execute("SELECT group_name FROM crypto_groups WHERE asset_key = ?", (target,)).fetchone()
        group = row[0] if row is not None else name
        set_crypto_group(conn, target, group)
    if source.startswith(GROUP_PREFIX):
        conn.execute("UPDATE crypto_groups SET group_name = ? WHERE group_name = ?",
                     (group, source[len(GROUP_PREFIX):]))
    else:
        set_crypto_group(conn, source, group)
    return group


def _deposited(conn: sqlite3.Connection, category_id: int, until: date) -> int:
    """Net versé (centimes) dans une sous-catégorie d'épargne jusqu'à `until` compris, sur tous les comptes, jambes
    miroir exclues. Borné : la valeur d'un mois passé ne se compare pas aux versements faits depuis."""
    return conn.execute("SELECT COALESCE(SUM(-amount_cents), 0) FROM transactions "
                        "WHERE category_id = ? AND mirror_of IS NULL AND op_date <= ?",
                        (category_id, until.isoformat())).fetchone()[0]


def _change(end: int | None, before: int | None) -> int | None:
    return None if end is None or before is None else end - before


def _rate(gap: int | None, deposited: int | None) -> float | None:
    """Gain rapporté au net versé ; None si rien n'est versé (ou si l'on a retiré plus que versé)."""
    return None if gap is None or not deposited or deposited < 0 else round(gap / deposited, 4)


_WALLETS = "SELECT id, label, savings_category_id, provider, last_sync_at, last_error FROM wallets"


def _wallet_place(conn: sqlite3.Connection, row: tuple, as_of: date, before: date,
                  hidden: frozenset[str]) -> tuple[dict, _Snapshots, tuple[int, int, int] | None]:
    """Portefeuille ou compte boursier (ligne de _WALLETS) vu à `as_of`, ses relevés et celui qui donne sa valeur.

    La variation depuis `before` se partage entre l'argent versé (`deposited_period`) et le marché (`market_change`)."""
    wallet_id, label, category_id, provider, last_sync_at, last_error = row
    snaps = _Snapshots(conn, wallet_id)
    market = provider in MARKET_PROVIDERS
    if market:      # titres et espèces jamais masqués ; une position sans cours, valorisée au prix d'achat,
        found, past = snaps.at(as_of), snaps.at(before)      # est comptée dans l'unpriced_count du relevé
    else:
        found, past = snaps.visible_at(conn, as_of, hidden), snaps.visible_at(conn, before, hidden)
    value = None if found is None else found[0]
    change = _change(value, None if past is None else past[0])
    deposited = None if category_id is None else _deposited(conn, category_id, as_of)
    deposited_period = None if category_id is None else deposited - _deposited(conn, category_id, before)
    gap = _change(value, deposited)
    return ({"kind": "market" if market else "wallet", "provider": provider, "id": wallet_id, "name": label,
             "category_id": category_id, "value": value, "change": change, "deposited": deposited, "gap": gap,
             "gap_rate": _rate(gap, deposited), "deposited_period": deposited_period,
             "market_change": _change(change, deposited_period), "unknown": value is None,
             "read_at": snaps.taken_at(as_of),                              # relevé qui donne la valeur affichée
             "last_sync_at": last_sync_at, "last_error": last_error},       # dernière actualisation (réussie, échec)
            snaps, found)


def wallet_detail(conn: sqlite3.Connection, wallet_id: int, period: Period, today: date) -> dict | None:
    """Page d'un placement : sa carte, sa valeur face au net versé depuis le premier versement ou relevé, ses versements
    et, pour Kraken, l'origine du gain (`history`, None sans historique importé), jusqu'à la fin de la période. None si le
    portefeuille n'existe pas."""
    row = conn.execute(f"{_WALLETS} WHERE id = ?", (wallet_id,)).fetchone()
    if row is None:
        return None
    as_of, hidden = min(period.end, today), hidden_mints(conn)
    place, snaps, found = _wallet_place(conn, row, as_of, period.start - timedelta(days=1), hidden)
    operations = [] if place["category_id"] is None else conn.execute(
        "SELECT t.id, t.op_date, t.label, a.label, -t.amount_cents FROM transactions t "
        "JOIN accounts a ON a.id = t.account_id WHERE t.category_id = ? AND t.mirror_of IS NULL AND t.op_date <= ? "
        "ORDER BY t.op_date, t.id", (place["category_id"], as_of.isoformat())).fetchall()
    days, total = [o[1] for o in operations], [0, *accumulate(o[4] for o in operations)]
    first = min((d for d in (snaps.first_day(), date.fromisoformat(days[0]) if days else None) if d), default=None)
    masked = frozenset() if place["kind"] == "market" else hidden
    return {"as_of": as_of, "place": place, "tracked_since": snaps.first_day(),
            "series": [] if first is None else [
                {"date": day, "value": snaps.visible_value(conn, day, masked),
                 "deposited": None if place["category_id"] is None else total[bisect_right(days, day.isoformat())]}
                for day in _sample_days(first, as_of)],
            "operations": [{"id": i, "date": day, "label": label, "account": account, "amount": cents}
                           for i, day, label, account, cents in operations[:-OPERATIONS_MAX - 1:-1]],
            "operations_total": len(operations),
            "history": kraken_costs.breakdown(conn, wallet_id, place, None if found is None else found[1], snaps.ignored, hidden)}


def dashboard(conn: sqlite3.Connection, period: Period, today: date) -> dict:
    as_of = min(period.end, today)
    before = period.start - timedelta(days=1)
    hidden = hidden_mints(conn)
    places, savings_values, wallet_places, retained = [], [], [], []
    market_places, market_unpriced, ignored = [], 0, frozenset()
    for account_id, label in conn.execute("SELECT id, label FROM accounts WHERE kind = 'savings' ORDER BY id"):
        ledger = _Ledger(conn, account_id)
        value = ledger.value(as_of)
        savings_values.append(value)
        places.append({"kind": "savings", "id": account_id, "name": label,
                       "category_id": savings_category_for_account(conn, account_id, create=False),
                       "value": value, "change": _change(value, ledger.value(before)),
                       "deposited": None, "gap": None, "unknown": value is None,
                       "balance_source": ledger.source(as_of), "balance_as_of": ledger.as_of(as_of)})
    for row in conn.execute(f"{_WALLETS} ORDER BY id").fetchall():
        place, snaps, found = _wallet_place(conn, row, as_of, before, hidden)
        market = place["kind"] == "market"
        ignored |= snaps.ignored
        if found is not None:
            if market:
                market_unpriced += found[2]
            else:
                retained.append(found)
        (market_places if market else wallet_places).append(place)
        places.append(place)

    savings_value = _sum_known(savings_values)
    wallet_values = [p["value"] for p in wallet_places]
    crypto_value = _sum_known(wallet_values)
    comparable = [p for p in wallet_places if p["value"] is not None and p["deposited"] is not None]
    crypto_deposited = _sum_known([p["deposited"] for p in comparable])       # même ensemble que compared_value
    compared_value = _sum_known([p["value"] for p in comparable])
    crypto_gap = _change(compared_value, crypto_deposited)
    # Part du marché : seulement si elle est connue partout, sinon la somme n'aurait pas de sens.
    split = bool(comparable) and all(p["market_change"] is not None for p in comparable)
    compared_partial = len(comparable) < sum(1 for v in wallet_values if v is not None)
    market_values = [p["value"] for p in market_places]
    market_value = _sum_known(market_values)

    places.sort(key=lambda p: (p["value"] is None, -(p["value"] or 0)))
    known = [p for p in places if p["value"] is not None]
    changes = [p["change"] for p in known if p["change"] is not None]
    scope = None if not changes else ("all" if len(changes) == len(known) else "partial")

    categories = crypto_categories(conn, [snapshot_id for _, snapshot_id, _ in retained], hidden, ignored)
    by_asset: dict[str, int] = {}
    if savings_value is not None and savings_value > 0:
        by_asset["Livrets"] = savings_value
    for category in categories:                 # mêmes parts que la répartition des cryptos (fusions comprises)
        by_asset[category["name"]] = by_asset.get(category["name"], 0) + category["value"]
    if market_value is not None and market_value > 0:
        by_asset[MARKET_SLICE] = by_asset.get(MARKET_SLICE, 0) + market_value

    return {
        "as_of": as_of,
        "total": {"value": _sum_known([savings_value, crypto_value, market_value]),
                  "change": sum(changes) if changes else None,
                  "change_scope": scope},
        "savings": {"value": savings_value, "count": len(savings_values),
                    "unknown_count": sum(1 for v in savings_values if v is None)},
        "crypto": {"value": crypto_value, "count": len(wallet_places),
                   "unread_count": sum(1 for v in wallet_values if v is None),
                   "unpriced_count": sum(unpriced for _, _, unpriced in retained), "deposited": crypto_deposited,
                   "compared_value": compared_value, "compared_partial": compared_partial,
                   "gap": crypto_gap, "gap_rate": _rate(crypto_gap, crypto_deposited),
                   "deposited_period": sum(p["deposited_period"] for p in comparable) if split else None,
                   "market_change": sum(p["market_change"] for p in comparable) if split else None,
                   "tracked_since": crypto_tracked_since(conn)},
        "market": {"value": market_value, "count": len(market_places),
                   "unread_count": sum(1 for v in market_values if v is None), "unpriced_count": market_unpriced,
                   "tracked_since": market_tracked_since(conn)},
        "places": places,
        "allocation": {"by_place": [{"name": p["name"], "value": p["value"]} for p in known if p["value"] > 0],
                       "by_asset": _group_slices(by_asset)},
        "series": series(conn, period.start, as_of),
        "crypto_categories": categories,
    }
