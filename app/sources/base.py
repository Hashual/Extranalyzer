"""Objets communs à toutes les sources externes : ce qu'une source a récupéré pour un compte Extranalyzer.

Une source (Enable Banking aujourd'hui, Kraken plus tard) traduit son API en ces objets ; `app.sources.service`
les écrit en base sans rien savoir de la source.
"""
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

MAX_CENTS = 10 ** 15      # borne d'une valeur en centimes : l'entier SQLite plafonne à 2^63


def storable(text: str) -> str:
    """Texte enregistrable : un emoji coupé en deux par la source n'est pas encodable en UTF-8 et ferait échouer
    l'écriture ; le demi-caractère devient « ? »."""
    return text.encode("utf-8", "replace").decode("utf-8")


def value_cents(amount: Decimal, price: Decimal, rounding: str | None = None) -> int | None:
    """Valeur d'une position en centimes ; None si elle est incalculable ou démesurée (jamais enregistrable en base).
    `rounding` None : arrondi au pair, comme `to_cents`."""
    try:
        cents = (amount * price).scaleb(2).to_integral_value(rounding)
        return int(cents) if abs(cents) < MAX_CENTS else None
    except ArithmeticError:
        return None


@dataclass(frozen=True)
class FetchedTransaction:
    op_date: date
    value_date: date | None
    label: str
    amount: Decimal          # < 0 débit, > 0 crédit
    raw: dict = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class FetchedBalance:
    amount: Decimal          # solde comptable signé
    reference_date: date


@dataclass
class AccountFetch:
    """Résultat de la récupération d'un compte. `error` non nul : rien n'est écrit pour ce compte."""
    account_id: int
    transactions: list[FetchedTransaction]
    balance: FetchedBalance | None = None
    rejected: int = 0        # opérations reçues mais inutilisables (devise, date absente…)
    error: str | None = None
    external_id: int | None = None   # ligne `external_accounts` d'origine, le cas échéant
