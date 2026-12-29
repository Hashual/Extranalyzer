"""Cours passés en euros des opérations sans euros (échange entre cryptos, crypto venue ou partie ailleurs).

Cours publics de Kraken : seuls des noms de paires sont envoyés, jamais une quantité ni une date. Kraken ne garde que 720
bougies par durée : on prend la plus fine qui couvre encore la date (1 h, 4 h, 1 jour, puis 1 semaine).
"""
import sqlite3
import time
from bisect import bisect_right
from collections.abc import Callable, Iterable
from datetime import datetime
from decimal import Decimal

from app.sources.enablebanking.link import Runner
from app.sources.kraken.client import KrakenClient, KrakenError
from app.sources.kraken.holdings import EUR, RAW_ALIASES, USD, _base_code, _decimal, _pair_index
from app.sources.kraken.ledger import events, load, symbol

CANDLES = (60, 240, 1440, 10080)            # minutes
PAUSE_S = 0.5                               # entre deux lectures : la limite publique est d'environ une par seconde et par paire


class _History:
    def __init__(self, client: KrakenClient, pause: Callable[[float], None]):
        self._client, self._pause = client, pause
        self._assets = client.assets()
        self._index = _pair_index(client.asset_pairs())
        self._candles: dict[tuple[str, int], tuple[list[int], list[str]]] = {}

    def _read(self, pair: str, minutes: int) -> tuple[list[int], list[str]]:
        key = (pair, minutes)
        if key not in self._candles:
            if self._candles:
                self._pause(PAUSE_S)
            rows = self._client.ohlc(pair, minutes)
            self._candles[key] = ([start for start, _ in rows], [price for _, price in rows])
        return self._candles[key]

    def _at(self, pair: str, moment: int, now: int) -> Decimal | None:
        for minutes in CANDLES:
            if now - moment >= 719 * minutes * 60:
                continue
            starts, values = self._read(pair, minutes)
            i = bisect_right(starts, moment) - 1
            if i >= 0 and moment - starts[i] < 2 * minutes * 60:       # bougie du moment, ou la précédente si elle manque
                price = _decimal(values[i])
                return price if price is not None and price > 0 else None
        return None

    def price(self, name: str, moment: int, now: int) -> Decimal | None:
        base = _base_code(name, self._assets)
        base = RAW_ALIASES.get(base, base)                  # ETH2, encore au catalogue, passe avant XETH
        eur_usd = self._index.get((EUR, USD))
        if base == USD:
            rate = self._at(eur_usd, moment, now) if eur_usd else None
            return None if rate is None else 1 / rate
        if pair := self._index.get((base, EUR)):
            return self._at(pair, moment, now)
        pair = self._index.get((base, USD))
        if pair is None or eur_usd is None:
            return None
        price, rate = self._at(pair, moment, now), self._at(eur_usd, moment, now)
        return None if price is None or rate is None else price / rate


def _missing(conn: sqlite3.Connection, wallet_id: int) -> list[tuple[str, str, int]]:
    """(txid, symbole, instant) des lignes dont le cours manque, une par actif et par opération."""
    entries = load(conn, wallet_id)
    first: dict[tuple[str, str], str] = {}
    for e in entries:
        first.setdefault((e.refid or e.txid, symbol(e.asset)), e.txid)
    return [(first[event.key, name], name, int(datetime.fromisoformat(event.at).timestamp()))
            for event in events(entries) for name in sorted(event.needs_price)]


def fill(client: KrakenClient, read: Runner, write: Runner, wallet_id: int, now: datetime,
         pause: Callable[[float], None] = time.sleep) -> int:
    """Cherche les cours manquants et les enregistre ; renvoie le nombre de cours encore inconnus.

    Le réseau est lu hors du verrou d'écriture. Une panne garde les cours déjà lus : le reste attend le prochain passage."""
    missing = read(lambda conn: _missing(conn, wallet_id))
    if not missing:
        return 0
    found: list[tuple[str, int, str]] = []
    try:
        history = _History(client, pause)
        for txid, name, moment in missing:
            price = history.price(name, moment, int(now.timestamp()))
            if price is not None:
                found.append((str(price), wallet_id, txid))
    except KrakenError:
        pass
    if found:
        write(lambda conn: _save(conn, found))
    return len(missing) - len(found)


def _save(conn: sqlite3.Connection, found: Iterable[tuple[str, int, str]]) -> None:
    conn.executemany("UPDATE kraken_ledger SET price_eur = ? WHERE wallet_id = ? AND txid = ?", found)
    conn.commit()
