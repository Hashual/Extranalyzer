"""D'où vient le gain ou la perte d'un compte Kraken : frais, échanges, transferts, et variation de ce qui est encore détenu.

L'historique importé est rejoué depuis le début, chaque crypto gardant son prix d'achat moyen :
- un achat ajoute sa valeur au prix d'achat ; un échange ou une vente en retire la part vendue, et l'écart avec la valeur obtenue
  est un gain ou une perte réalisés ;
- une crypto envoyée ailleurs emporte son prix d'achat ; une crypto venue d'ailleurs entre à son cours du jour ;
- une récompense entre à 0 € : sa valeur fait partie de la variation de ce qui est détenu ;
- la valeur d'un échange est son montant en euros, sinon celle de la jambe en monnaie stable, sinon celle de la crypto cédée, au
  cours public du moment.
Les parts s'additionnent au centime : la variation de ce qui est détenu est le reste. Calcul en lecture seule, montants en centimes."""
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from app.sources.kraken.ledger import EUR, Event, events, load

STABLES = {"EURC", "EURT", "EURQ", "EURR", "USDC", "USDT", "USDG", "USDQ", "USDR", "DAI", "PYUSD", "USD"}
LISTED = 50                                 # échanges et transferts affichés, les plus récents
_ZERO = Decimal(0)
_TOLERANCE = Decimal("0.01")                # récompenses en attente de versement
_NOTICEABLE = 100                           # centimes : en dessous, un écart de quantité n'est pas signalé


def _cents(euros: Decimal) -> int:
    return int((euros * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


@dataclass
class _Book:
    """Avoirs et prix d'achat, et totaux en euros depuis le premier événement."""
    held: dict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    cost: dict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    paid_in: Decimal = _ZERO                # euros déposés moins euros retirés
    fees: Decimal = _ZERO
    realized: Decimal = _ZERO
    sent_out: Decimal = _ZERO               # prix d'achat des cryptos envoyées ailleurs
    received: Decimal = _ZERO
    other: Decimal = _ZERO                  # récompenses en euros, ajustements
    rewards: dict[str, Decimal] = field(default_factory=lambda: defaultdict(Decimal))
    unpriced: int = 0
    short: set[str] = field(default_factory=set)        # vendu plus que détenu : il manque le début de l'historique
    exchanges: list[dict] = field(default_factory=list)
    moves: list[dict] = field(default_factory=list)

    def add(self, name: str, amount: Decimal, cost: Decimal) -> None:
        self.held[name] += amount
        self.cost[name] += amount if name == EUR else cost

    def take(self, name: str, amount: Decimal) -> Decimal:
        """Retire une quantité et renvoie son prix d'achat."""
        held = self.held[name]
        if amount > held + max(abs(held) * Decimal("0.0001"), Decimal("0.00000001")) and name != EUR:
            self.short.add(name)
        cost = amount if name == EUR else self.cost[name] * min(Decimal(1), amount / held) if held > 0 else _ZERO
        self.held[name] = held - amount
        self.cost[name] -= cost
        return cost


def _value(event: Event, side: dict[str, Decimal]) -> Decimal | None:
    """Valeur en euros d'un côté de l'échange, None si un cours manque."""
    total = _ZERO
    for name, amount in side.items():
        price = Decimal(1) if name == EUR else event.prices.get(name)
        if price is None:
            return None
        total += amount * price
    return total


def _exchange(book: _Book, event: Event) -> None:
    sold = {name: -amount for name, amount in event.amounts.items() if amount < 0}
    bought = {name: amount for name, amount in event.amounts.items() if amount > 0}
    sides = [side for side in (sold, bought) if set(side) == {EUR}] + [
        side for side in (sold, bought) if set(side) <= STABLES] + [sold, bought]
    value = next((v for side in sides if (v := _value(event, side)) is not None), None)
    # Frais, dans l'actif de la ligne : au même cours que l'échange.
    sold_parts, bought_parts = _shares(event, sold), _shares(event, bought)
    carried = value is None
    if carried:                                         # cours inconnu : le prix d'achat est reporté, ni gain ni perte
        book.unpriced += 1
        value = sum((book.take(name, amount) for name, amount in sold.items()), _ZERO)
        cost = value
    else:
        cost = sum((book.take(name, amount) for name, amount in sold.items()), _ZERO)
    fees, extra_cost = _ZERO, _ZERO
    for name, fee in event.fees.items():
        if name in bought:
            fees += value * bought_parts[name] * fee / bought[name]
        elif name in sold:
            worth = value * sold_parts[name] * fee / sold[name]
            taken = book.take(name, fee)
            fees += taken if carried else worth
            extra_cost += _ZERO if carried else taken - worth
        else:
            fees += book.take(name, fee)
    for name, amount in bought.items():
        fee = event.fees.get(name, _ZERO)
        book.add(name, amount - fee, value * bought_parts[name] * (amount - fee) / amount)
    gain = value - cost - extra_cost
    book.fees += fees
    book.realized += gain
    book.exchanges.append({
        "date": event.at[:10], "sold": _quantities(sold), "bought": _quantities(bought),
        "value": None if carried else _cents(value), "fees": _cents(fees),
        "gain": None if carried or set(sold) == {EUR} else _cents(gain)})


def _shares(event: Event, side: dict[str, Decimal]) -> dict[str, Decimal]:
    """Part de chaque actif dans la valeur d'un côté de l'échange (parts égales si un cours manque)."""
    total = _value(event, side)
    if len(side) == 1 or not total:
        return {name: Decimal(1) / len(side) for name in side}
    return {name: amount * (Decimal(1) if name == EUR else event.prices[name]) / total for name, amount in side.items()}


def _quantities(side: dict[str, Decimal]) -> list[dict]:
    return [{"symbol": name, "quantity": str(amount)} for name, amount in side.items()]


def _move(book: _Book, event: Event) -> None:
    for name, amount in event.amounts.items():
        fee = event.fees.get(name, _ZERO)
        if name == EUR:
            book.add(EUR, amount, amount)
            book.paid_in += amount
            book.fees += book.take(EUR, fee)
            continue
        price = event.prices.get(name)
        if price is None:
            book.unpriced += 1
        worth = None if price is None else abs(amount) * price
        if amount > 0:
            book.add(name, amount, worth or _ZERO)
            book.received += worth or _ZERO
        else:
            book.sent_out += book.take(name, -amount)
        book.fees += book.take(name, fee)
        book.moves.append({"date": event.at[:10], "symbol": name, "quantity": str(amount),
                           "value": None if worth is None else _cents(worth if amount > 0 else -worth)})


def replay(found: list[Event]) -> _Book:
    book = _Book()
    for event in found:
        if event.kind == "exchange":
            _exchange(book, event)
        elif event.kind == "move":
            _move(book, event)
        else:                                           # récompense, ajustement, ou frais seuls (placement)
            for name, amount in event.amounts.items():
                if name == EUR:
                    book.add(EUR, amount, amount)
                    book.other += amount
                elif amount > 0:                        # nette de la commission de Kraken, qui n'a rien coûté
                    net = amount - event.fees.get(name, _ZERO)
                    book.add(name, net, _ZERO)
                    book.rewards[name] += net
                else:
                    book.other -= book.take(name, -amount)
            for name, fee in event.fees.items():
                if name == EUR or event.amounts.get(name, _ZERO) <= 0:
                    book.fees += book.take(name, fee)
    return book


def breakdown(conn: sqlite3.Connection, wallet_id: int, place: dict, snapshot_id: int | None,
              ignored: frozenset[int], hidden: frozenset[str]) -> dict | None:
    """Décomposition de `place["gap"]` à la date du relevé affiché. None sans historique importé.

    `ignored` : positions du relevé comptées deux fois (voir app/sources/kraken/history.py) ; `hidden` : jetons masqués, absents
    de la valeur affichée."""
    first, last, count = conn.execute("SELECT MIN(at), MAX(at), COUNT(*) FROM kraken_ledger WHERE wallet_id = ?",
                                      (wallet_id,)).fetchone()
    if not count:
        return None
    result = {"first": first[:10], "last": last[:10], "count": count, "parts": None}
    if place["value"] is None or snapshot_id is None:
        return result
    book = replay(events(load(conn, wallet_id, place["read_at"])))
    paid_in = _cents(book.paid_in)
    deposited = paid_in if place["deposited"] is None else place["deposited"]
    parts = {"fees": -_cents(book.fees), "realized": _cents(book.realized), "sent_out": -_cents(book.sent_out),
             "received": _cents(book.received), "other": _cents(book.other), "in_transit": paid_in - deposited}
    assets = _assets(conn, book, snapshot_id, ignored, hidden)
    parts["hidden"] = -sum(a["cost"] for a in assets if a["hidden"])
    gap = place["value"] - deposited
    parts["latent"] = gap - sum(parts.values())
    return {**result, "paid_in": paid_in, "deposited": deposited, "gap": gap, "value": place["value"], "parts": parts,
            "assets": [{k: v for k, v in a.items() if k not in ("mismatch", "hidden")} for a in assets
                       if not a["hidden"] and (a["value"] or a["cost"])],
            "exchanges": book.exchanges[:-LISTED - 1:-1], "exchanges_total": len(book.exchanges),
            "moves": book.moves[:-LISTED - 1:-1], "moves_total": len(book.moves), "unpriced": book.unpriced,
            "missing_start": sorted(book.short), "mismatch": [a["symbol"] for a in assets if a["mismatch"]]}


def _assets(conn: sqlite3.Connection, book: _Book, snapshot_id: int, ignored: frozenset[int],
            hidden: frozenset[str]) -> list[dict]:
    """Par actif : quantité et valeur du relevé, prix d'achat de l'historique ; `mismatch` si les quantités diffèrent."""
    amounts: dict[str, Decimal] = defaultdict(Decimal)
    values: dict[str, int] = defaultdict(int)
    masked: set[str] = set()
    shown: set[str] = set()
    for position_id, name, kind, mint, amount, cents in conn.execute(
            "SELECT id, COALESCE(symbol, mint), kind, mint, amount, value_eur_cents FROM wallet_positions "
            "WHERE snapshot_id = ?", (snapshot_id,)):
        (masked if kind == "token" and mint in hidden else shown).add(name)
        if position_id not in ignored:
            amounts[name] += Decimal(amount)
            values[name] += cents or 0
    found = []
    for name in sorted(set(amounts) | {n for n, q in book.held.items() if q}):
        read, replayed, cost = amounts[name], book.held[name], _cents(book.cost[name])
        gap = abs(read - replayed)
        worth = (gap / read * values[name] if read and values[name] else gap * 100 if name == EUR
                 else abs(cost) if not read else _ZERO)
        found.append({"symbol": name, "quantity": str(read), "value": values[name], "cost": cost,
                      "gain": values[name] - cost, "rewards": str(book.rewards.get(name, _ZERO)), "hidden": name in masked - shown,
                      "mismatch": gap > max(read, replayed) * _TOLERANCE and worth > _NOTICEABLE})
    return sorted(found, key=lambda a: (-a["value"], a["symbol"]))
