"""Lecture du PEA et du compte-titres Trade Republic en positions valorisées en euros, au format des portefeuilles
Solana (`Position`, `WalletReading`).

- Comptes : numéros de compte-titres lus dans les claims du jeton de session, sans appel réseau.
- Positions : `compactPortfolioByType`, sous `categories[].positions[]` ; nombres en chaînes, nom pris dans la position.
- Cours : `ticker` sur la place préférée (LSX) ; seulement si elle refuse ou ne répond pas, `instrument` puis `ticker`
  sur la première autre place de `exchangeIds`. Au plus une demande de cours par ISIN et par lecture.
- Sans cours : valorisée au prix moyen d'achat × quantité (`price_source = 'buy_in'`), comptée dans `unpriced_count`.
- Espèces : jamais lues (`availableCash` ne renvoie que le compte espèces principal, déjà suivi par Enable Banking).

Les réponses sont non fiables : une position mal formée est ignorée et comptée (journal sans ISIN, quantité, montant
ni numéro de compte), jamais de plantage.
"""
import logging
import re
from decimal import ROUND_HALF_UP, Decimal

from app.sources.solana.holdings import Position, WalletReading
from app.sources.traderepublic.client import PREFERRED_VENUE, Session, Stream, TRError

log = logging.getLogger(__name__)

WRAPPERS = {"pea": "tax_wrapper_fr", "cto": "default"}     # enveloppe -> clé des claims (act.acc.owner)
ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
VENUE_RE = re.compile(r"^[A-Z0-9]{2,8}$")
FATAL_CODES = {"NETWORK"}      # flux coupé : la lecture échoue plutôt que de tout valoriser au prix d'achat

Prices = dict[str, Decimal | None]      # ISIN -> cours en euros (None : aucun cours trouvé)


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _decimal(value) -> Decimal | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        d = Decimal(str(value).strip())
    except ArithmeticError:
        return None
    return d if d.is_finite() else None


def _cents(euros: Decimal) -> int:
    return int((euros * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def securities_accounts(session: Session) -> dict[str, str]:
    """Numéro de compte-titres de chaque enveloppe présente dans les claims (`{"pea": …, "cto": …}`)."""
    owner = _dict(_dict(_dict(session.claims().get("act")).get("acc")).get("owner"))
    found = {}
    for wrapper, key in WRAPPERS.items():
        sec = _dict(owner.get(key)).get("sec")
        if isinstance(sec, list) and sec and isinstance(sec[0], str) and sec[0]:
            found[wrapper] = sec[0]
    return found


def _ask(stream: Stream, payload: dict) -> dict | list | None:
    """Réponse d'un abonnement facultatif ; None si Trade Republic refuse, ne répond pas ou répond mal."""
    try:
        return stream.request(payload)
    except TRError as exc:
        if exc.code in FATAL_CODES:
            raise
        return None


def _ticker_price(stream: Stream, isin: str, venue: str) -> Decimal | None:
    last = _dict(_dict(_ask(stream, {"type": "ticker", "id": f"{isin}.{venue}"})).get("last"))
    price = _decimal(last.get("price"))
    return price if price is not None and price > 0 else None


def _fallback_venue(stream: Stream, isin: str) -> str | None:
    venues = _dict(_ask(stream, {"type": "instrument", "id": isin})).get("exchangeIds")
    for venue in venues if isinstance(venues, list) else []:
        if isinstance(venue, str) and VENUE_RE.match(venue) and venue != PREFERRED_VENUE:
            return venue
    return None


def _price(stream: Stream, isin: str, prices: Prices) -> Decimal | None:
    if isin not in prices:
        price = _ticker_price(stream, isin, PREFERRED_VENUE)
        if price is None:
            venue = _fallback_venue(stream, isin)
            price = _ticker_price(stream, isin, venue) if venue else None
        prices[isin] = price
    return prices[isin]


def _position(stream: Stream, raw, prices: Prices) -> Position | None:
    """Position valorisée ; None si elle est mal formée ou impossible à valoriser."""
    if not isinstance(raw, dict):
        return None
    isin, amount = raw.get("isin"), _decimal(raw.get("netSize"))
    if not isinstance(isin, str) or not ISIN_RE.match(isin) or amount is None or amount <= 0:
        return None
    name = raw.get("name") if isinstance(raw.get("name"), str) and raw.get("name") else isin
    price, source = _price(stream, isin, prices), "traderepublic"
    if price is None:
        price, source = _decimal(raw.get("averageBuyIn")), "buy_in"
        if price is None or price < 0:
            return None
    return Position("security", amount, mint=isin, symbol=name, name=name, price_eur=price, price_source=source,
                    value_eur_cents=_cents(price * amount))


def read_wrapper(stream: Stream, sec_acc_no: str, prices: Prices | None = None) -> WalletReading:
    """Positions d'un compte-titres. TRError si le portefeuille est refusé ou de forme inattendue."""
    answer = stream.request({"type": "compactPortfolioByType", "secAccNo": sec_acc_no})
    categories = answer.get("categories") if isinstance(answer, dict) else None
    if not isinstance(categories, list):
        raise TRError(0, "INVALID_JSON", "réponse inattendue de Trade Republic")
    prices = {} if prices is None else prices
    positions, skipped = [], 0
    for category in categories:
        raws = _dict(category).get("positions")
        for raw in raws if isinstance(raws, list) else []:
            position = _position(stream, raw, prices)
            if position is None:
                skipped += 1
            else:
                positions.append(position)
    if skipped:
        log.warning("Trade Republic : %d position(s) ignorée(s) (champ manquant ou invalide)", skipped)
    return WalletReading(positions=positions,
                         total_eur_cents=sum(p.value_eur_cents for p in positions),
                         unpriced_count=sum(1 for p in positions if p.price_source == "buy_in"))


def read_all(session: Session, stream: Stream) -> dict[str, WalletReading]:
    """Relevé de chaque enveloppe trouvée dans les claims ; un cours n'est demandé qu'une fois par ISIN."""
    prices: Prices = {}
    return {wrapper: read_wrapper(stream, number, prices) for wrapper, number in securities_accounts(session).items()}
