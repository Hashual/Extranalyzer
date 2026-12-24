"""Ce que les données de l'application disent pour chaque fiche fiscale : comptes concernés, argent versé et reçu en retour,
intérêts vus, dépenses au libellé évocateur. Jamais un montant « à déclarer » : seulement ce qui a été vu.

Une sonde reçoit la base et l'année, et renvoie les faits de la fiche, ou None si la fiche ne concerne pas cette base.
Aucune valeur de relevé n'est lue : les anciens relevés Kraken comptent des placements deux fois
(app/sources/kraken/history.py). Montants en centimes."""
import re
import sqlite3
from collections.abc import Callable
from datetime import date

from app.fiscal.rules import Topic
from app.sources.traderepublic.runtime import ADDRESSES
from app.sources.traderepublic.runtime import PROVIDER as TRADE_REPUBLIC
from app.store.repo import fold

CRYPTO_PROVIDERS = ("kraken", "solana")
_EXEMPT = ("LIVRET A", "LIVRET BLEU", "LIVRET JEUNE", "LDDS", "LDD", "LEP", "DEVELOPPEMENT DURABLE", "EPARGNE POPULAIRE")
_CEL = ("CEL", "EPARGNE LOGEMENT")
_INTEREST = ("INTERET", "INTERETS")

Fact = dict
Probe = Callable[[sqlite3.Connection, int], list[Fact] | None]


def words(text: str) -> str:
    """Majuscules sans accents ni ponctuation : « Épargne-Logement » → « EPARGNE LOGEMENT »."""
    return " ".join(re.sub(r"[^A-Z0-9]+", " ", fold(text)).split())


def matcher(patterns: tuple[str, ...]) -> Callable[[str], bool]:
    """Vrai si l'un des motifs figure dans le texte (déjà passé par `words`), en mots entiers."""
    if not patterns:
        return lambda text: False
    found = re.compile(rf"\b(?:{'|'.join(re.escape(words(p)) for p in patterns)})\b").search
    return lambda text: found(text) is not None


def _fact(text: str, amount: int | None = None, kind: str | None = None, hint: bool = False) -> Fact:
    return {"text": text, "amount": amount, "kind": None if amount is None else kind, "hint": hint}


def _bounds(year: int) -> tuple[str, str]:
    return f"{year}-01-01", f"{year}-12-31"


def _listing(items: list[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} et {items[-1]}"


# --- Portefeuilles et comptes boursiers ----------------------------------------------------------------------------

def _wallets(conn: sqlite3.Connection, providers: tuple[str, ...], address: str | None = None) -> list[tuple]:
    marks = ",".join("?" * len(providers))
    return conn.execute(f"SELECT id, label, savings_category_id FROM wallets WHERE provider IN ({marks}) "
                        "AND (? IS NULL OR address = ?) ORDER BY id", (*providers, address, address)).fetchall()


def _followed(conn: sqlite3.Connection, wallet_id: int, label: str) -> Fact:
    first = conn.execute("SELECT MIN(taken_at) FROM wallet_snapshots WHERE wallet_id = ? AND status = 'ok'",
                         (wallet_id,)).fetchone()[0]
    since = f", suivi depuis le {date.fromisoformat(first[:10]):%d/%m/%Y}" if first else ""
    return _fact(f"« {label} » est relié à l'appli{since}.")


def _accounts_probe(providers: tuple[str, ...], address: str | None = None) -> Probe:
    def probe(conn: sqlite3.Connection, year: int) -> list[Fact] | None:
        return [_followed(conn, i, label) for i, label, _ in _wallets(conn, providers, address)] or None
    return probe


def _flows(conn: sqlite3.Connection, category_id: int, year: int) -> tuple[int, int]:
    """(versé, reçu en retour) dans l'année pour une sous-catégorie d'épargne, jambes miroir exclues (comme `_deposited`)."""
    return conn.execute(
        "SELECT COALESCE(SUM(CASE WHEN amount_cents < 0 THEN -amount_cents END), 0), "
        "COALESCE(SUM(CASE WHEN amount_cents > 0 THEN amount_cents END), 0) FROM transactions "
        "WHERE category_id = ? AND mirror_of IS NULL AND op_date BETWEEN ? AND ?",
        (category_id, *_bounds(year))).fetchone()


def _crypto_sales(conn: sqlite3.Connection, year: int) -> list[Fact] | None:
    by_category: dict[int | None, list[str]] = {}
    for _, label, category in _wallets(conn, CRYPTO_PROVIDERS):
        by_category.setdefault(category, []).append(f"« {label} »")
    if not by_category:
        return None
    found = []
    for category, labels in by_category.items():
        names = _listing(labels)
        if category is None:
            found.append(_fact(f"{names} : versements et retours non suivis, faute de catégorie d'épargne associée."))
            continue
        paid, back = _flows(conn, category, year)
        found.append(_fact(f"Versé vers {names} en {year}, vu dans vos opérations", paid, "savings"))
        if back:
            found += [_fact(f"Reçu de {names} sur vos comptes en {year}", back, "savings"),
                      _fact(f"De l'argent est revenu de {names} : c'est souvent le signe d'une vente.", hint=True)]
    return found


def _crypto_staking(conn: sqlite3.Connection, year: int) -> list[Fact] | None:
    wallets = _wallets(conn, CRYPTO_PROVIDERS)
    if not wallets:
        return None
    found = []
    for wallet_id, label, _ in wallets:
        symbols = [row[0] for row in conn.execute(
            "SELECT DISTINCT COALESCE(p.symbol, 'crypto') FROM wallet_positions p "
            "JOIN wallet_snapshots s ON s.id = p.snapshot_id WHERE s.wallet_id = ? AND s.status = 'ok' "
            "AND p.kind = 'stake' AND substr(s.taken_at, 1, 10) BETWEEN ? AND ? ORDER BY 1", (wallet_id, *_bounds(year)))]
        if symbols:
            found.append(_fact(f"Placement vu dans « {label} » en {year} : {_listing(symbols)}. "
                               "Il a pu rapporter des récompenses.", hint=True))
    return found or [_fact(f"Aucun placement de cryptos vu dans les relevés de {year}.")]


# --- Comptes d'épargne ------------------------------------------------------------------------------------------------

def _savings_kind(label: str) -> str:
    text = words(label)
    return "exempt" if matcher(_EXEMPT)(text) else "cel" if matcher(_CEL)(text) else "other"


def _savings_probe(kind: str) -> Probe:
    def probe(conn: sqlite3.Connection, year: int) -> list[Fact] | None:
        is_interest = matcher(_INTEREST)
        found = []
        for account_id, label in conn.execute(
                "SELECT id, label FROM accounts WHERE kind = 'savings' ORDER BY id").fetchall():
            if _savings_kind(label) != kind:
                continue
            interest = sum(cents for text, cents in conn.execute(
                "SELECT label, amount_cents FROM transactions WHERE account_id = ? AND amount_cents > 0 "
                "AND op_date BETWEEN ? AND ?", (account_id, *_bounds(year))) if is_interest(words(text)))
            found.append(_fact(f"« {label} » : intérêts vus en {year}", interest, "savings") if interest
                         else _fact(f"« {label} » : aucun intérêt vu en {year}."))
        return found or None
    return probe


# --- Comptes reliés à la banque : seul le pays de l'IBAN est utilisé ------------------------------------------------------

def _linked_countries(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """(nom, pays) de chaque compte relié, une fois par IBAN (un compte réapparaît à chaque nouvelle connexion)."""
    return [(name or "Compte sans nom", iban[:2].upper()) for iban, name in conn.execute(
        "SELECT iban, MAX(name) FROM external_accounts WHERE length(iban) > 2 GROUP BY iban ORDER BY MIN(id)")]


def _foreign_iban(conn: sqlite3.Connection, year: int) -> list[Fact] | None:
    return [_fact(f"« {name} » : IBAN qui commence par {country}.")
            for name, country in _linked_countries(conn) if country != "FR"] or None


def _other_accounts(conn: sqlite3.Connection, year: int) -> list[Fact]:
    french = sum(country == "FR" for _, country in _linked_countries(conn))
    if not french:
        return []
    return [_fact("1 compte relié à votre banque a un IBAN français : il n'est pas concerné." if french == 1 else
                  f"{french} comptes reliés à votre banque ont un IBAN français : ils ne sont pas concernés.")]


PROBES: dict[str, Probe] = {
    "kraken": _accounts_probe(("kraken",)),
    "solana": _accounts_probe(("solana",)),
    "crypto_sales": _crypto_sales,
    "crypto_staking": _crypto_staking,
    "traderepublic": _accounts_probe((TRADE_REPUBLIC,)),
    "pea": _accounts_probe((TRADE_REPUBLIC,), ADDRESSES["pea"]),
    "exempt_savings": _savings_probe("exempt"),
    "cel": _savings_probe("cel"),
    "other_savings": _savings_probe("other"),
    "foreign_iban": _foreign_iban,
    "other_accounts": _other_accounts,
    "expenses": lambda conn, year: [],
}


# --- Dépenses au libellé évocateur ----------------------------------------------------------------------------------------

def expenses(conn: sqlite3.Connection, year: int) -> list[dict]:
    """Débits de l'année sur les comptes courants, du plus récent au plus ancien, hors épargne et virements internes."""
    return [{"id": i, "date": day, "label": label, "amount": cents, "words": words(label)}
            for i, day, label, cents in conn.execute(
                "SELECT t.id, t.op_date, t.label, t.amount_cents FROM transactions t "
                "JOIN accounts a ON a.id = t.account_id LEFT JOIN categories c ON c.id = t.category_id "
                "WHERE a.kind = 'checking' AND t.amount_cents < 0 AND t.op_date BETWEEN ? AND ? "
                "AND t.mirror_of IS NULL AND COALESCE(c.kind, 'expense') = 'expense' "
                "AND NOT EXISTS (SELECT 1 FROM transactions m WHERE m.mirror_of = t.id) "
                "ORDER BY t.op_date DESC, t.id DESC", _bounds(year))]


def spotted(topic: Topic, operations: list[dict]) -> list[dict]:
    """Opérations dont le libellé évoque la fiche ; à confirmer par l'utilisateur."""
    wanted, unwanted = matcher(topic.patterns), matcher(topic.excluded)
    return [{key: o[key] for key in ("id", "date", "label", "amount")}
            for o in operations if wanted(o["words"]) and not unwanted(o["words"])]
