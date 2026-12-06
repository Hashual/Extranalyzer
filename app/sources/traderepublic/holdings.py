"""Lecture du PEA et du compte-titres Trade Republic en positions valorisées en euros, au format des portefeuilles
Solana (`Position`, `WalletReading`).

- Comptes : numéros de compte-titres lus dans les claims du jeton de session, sans appel réseau.
- Positions : `compactPortfolioByType`, sous `categories[].positions[]` ; nombres en chaînes, nom pris dans la position.
- Cours : `ticker` sur la place préférée (LSX, cotation en euros) seulement, au plus une demande par ISIN et par
  lecture. Après une première attente expirée, plus aucun cours n'est demandé pendant cette lecture.
- Sans cours : valorisée au prix moyen d'achat × quantité (`price_source = 'buy_in'`), comptée dans `unpriced_count`.
- Espèces : jamais lues (`availableCash` ne renvoie que le compte espèces principal, déjà suivi par Enable Banking).

Les réponses sont non fiables : une position mal formée (champ manquant, nombre invalide ou démesuré) est ignorée et
comptée (journal sans ISIN, quantité, montant ni numéro de compte), jamais de plantage.
"""
import logging
import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from app.sources.solana.holdings import Position, WalletReading
from app.sources.traderepublic.client import PREFERRED_VENUE, Session, Stream, TRError

log = logging.getLogger(__name__)

WRAPPERS = {"pea": "tax_wrapper_fr", "cto": "default"}     # enveloppe -> clé des claims (act.acc.owner)
ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
MAX_ADJUSTED = 11              # nombres reçus bornés à moins de 10^12 : au-delà, valeur jugée invalide
FATAL_CODES = {"NETWORK"}      # flux coupé : la lecture échoue plutôt que de tout valoriser au prix d'achat
MAX_CENTS = 10 ** 15           # valeur d'une position bornée (l'entier SQLite plafonne à 2^63) : au-delà, invalide


@dataclass
class PriceBook:
    """Cours d'une lecture : ISIN -> cours en euros (None : aucun cours) ; `stalled` après une attente expirée."""
    prices: dict[str, Decimal | None] = field(default_factory=dict)
    stalled: bool = False


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _decimal(value) -> Decimal | None:
    if value is None or isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        d = Decimal(str(value).strip())
    except ArithmeticError:
        return None
    return d if d.is_finite() and (d == 0 or d.adjusted() <= MAX_ADJUSTED) else None


def _cents(price: Decimal, amount: Decimal) -> int | None:
    """Valeur en centimes ; None si elle est incalculable ou démesurée (jamais enregistrable en base)."""
    try:
        cents = int((price * amount * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except ArithmeticError:
        return None
    return cents if abs(cents) < MAX_CENTS else None


def securities_accounts(session: Session) -> dict[str, str]:
    """Numéro de compte-titres de chaque enveloppe présente dans les claims (`{"pea": …, "cto": …}`)."""
    owner = _dict(_dict(_dict(session.claims().get("act")).get("acc")).get("owner"))
    found = {}
    for wrapper, key in WRAPPERS.items():
        sec = _dict(owner.get(key)).get("sec")
        if isinstance(sec, list) and sec and isinstance(sec[0], str) and sec[0]:
            found[wrapper] = sec[0]
    return found


def _ticker_price(stream: Stream, isin: str, book: PriceBook) -> Decimal | None:
    """Dernier cours sur LSX ; None si Trade Republic refuse, ne répond pas ou répond sans cours utilisable."""
    try:
        answer = stream.request({"type": "ticker", "id": f"{isin}.{PREFERRED_VENUE}"})
    except TRError as exc:
        if exc.code in FATAL_CODES:
            raise
        if exc.code == "TIMEOUT":
            book.stalled = True
        return None
    price = _decimal(_dict(_dict(answer).get("last")).get("price"))
    return price if price is not None and price > 0 else None


def _price(stream: Stream, isin: str, book: PriceBook) -> Decimal | None:
    if isin not in book.prices:
        if book.stalled:
            return None
        book.prices[isin] = _ticker_price(stream, isin, book)
    return book.prices[isin]


def _position(stream: Stream, raw, book: PriceBook) -> Position | None:
    """Position valorisée ; None si elle est mal formée ou impossible à valoriser."""
    if not isinstance(raw, dict):
        return None
    isin, amount = raw.get("isin"), _decimal(raw.get("netSize"))
    if not isinstance(isin, str) or not ISIN_RE.match(isin) or amount is None or amount <= 0:
        return None
    name = raw.get("name") if isinstance(raw.get("name"), str) and raw.get("name") else isin
    price, source = _price(stream, isin, book), "traderepublic"
    value = _cents(price, amount) if price is not None else None
    if value is None:
        price, source = _decimal(raw.get("averageBuyIn")), "buy_in"
        if price is None or price < 0:
            return None
        value = _cents(price, amount)
        if value is None:
            return None
    return Position("security", amount, mint=isin, symbol=name, name=name, price_eur=price, price_source=source,
                    value_eur_cents=value)


def read_wrapper(stream: Stream, sec_acc_no: str, book: PriceBook | None = None) -> WalletReading:
    """Positions d'un compte-titres. TRError si le portefeuille est refusé ou de forme inattendue, ou si le flux est
    coupé."""
    answer = stream.request({"type": "compactPortfolioByType", "secAccNo": sec_acc_no})
    categories = answer.get("categories") if isinstance(answer, dict) else None
    if not isinstance(categories, list):
        raise TRError(0, "INVALID_JSON", "réponse inattendue de Trade Republic")
    book = PriceBook() if book is None else book
    positions, skipped = [], 0
    for category in categories:
        raws = _dict(category).get("positions")
        for raw in raws if isinstance(raws, list) else []:
            position = _position(stream, raw, book)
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
    """Relevé de chaque enveloppe trouvée dans les claims (tout ou rien) ; cours partagés entre enveloppes."""
    book = PriceBook()
    return {wrapper: read_wrapper(stream, number, book) for wrapper, number in securities_accounts(session).items()}
