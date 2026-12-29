"""Historique Kraken (« Registres », ledgers.csv) : lecture du fichier exporté, enregistrement et regroupement en événements.

Une ligne du fichier est un mouvement d'un seul actif : `solde = ancien solde + amount - fee`, les frais étant dans l'actif de la
ligne. Les lignes d'une même opération (échange, achat instantané) partagent leur `refid`. Les colonnes sont lues par leur nom :
leur nombre et leur ordre ont changé au fil des versions de Kraken.
Une ligne illisible refuse tout le fichier : un historique incomplet donnerait des frais et des pertes faux.
"""
import csv
import io
import re
import sqlite3
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from app.sources.kraken.holdings import ALIASES, IGNORED, VARIANT, split_code

REQUIRED = ("txid", "refid", "time", "type", "asset", "amount", "fee")
MAX_ROWS = 200_000
EUR = "EUR"
# Codes historiques de Kraken, préfixés X (crypto) ou Z (monnaie). Les autres codes de quatre lettres (ZETA) sont de vrais noms.
_LEGACY = {"XXBT", "XETH", "XLTC", "XXRP", "XXDG", "XXLM", "XXMR", "XZEC", "XETC", "XREP", "XMLN", "XICN", "XXVN",
           "ZEUR", "ZUSD", "ZGBP", "ZCAD", "ZJPY", "ZAUD", "ZKRW"}
# Entrées et sorties de placement (staking, Earn) : l'actif reste chez Kraken.
_INTERNAL = {"allocation", "autoallocation", "autoallocate", "deallocation", "migration", "spottostaking", "stakingfromspot",
             "stakingtospot", "spotfromstaking"}
_MOVES = {"deposit", "withdrawal", "transfer", "custodytransfer"}      # entre Kraken et l'extérieur
_NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", re.ASCII)


class LedgerError(ValueError):
    """Fichier refusé (message destiné à l'utilisateur, sans contenu du fichier)."""


@dataclass(frozen=True)
class Entry:
    txid: str
    refid: str
    at: str                     # ISO 8601, UTC
    type: str
    subtype: str
    asset: str                  # code Kraken du fichier (XXBT, SOL.S…)
    amount: Decimal
    fee: Decimal
    price_eur: Decimal | None = None


@dataclass
class Event:
    """Opération : lignes de même refid, nettes par actif. Quantités hors frais, positives si l'actif arrive."""
    key: str
    at: str
    kind: str                   # exchange | move | income | internal | other
    amounts: dict[str, Decimal] = field(default_factory=dict)
    fees: dict[str, Decimal] = field(default_factory=dict)
    prices: dict[str, Decimal] = field(default_factory=dict)

    @property
    def needs_price(self) -> set[str]:
        """Actifs dont le cours du moment est nécessaire : échange sans euros, crypto venue ou partie ailleurs."""
        if self.kind not in ("exchange", "move") or EUR in self.amounts:
            return set()
        return set(self.amounts) - set(self.prices)


def symbol(code: str) -> str:
    """Symbole d'un code Kraken : XXBT → BTC, SOL03.S → SOL, ZEUR → EUR."""
    base, placed = split_code(code)
    if placed and (match := VARIANT.fullmatch(base)):
        base = match.group(1)
    if base in _LEGACY:
        base = base[1:]
    return ALIASES.get(base, base)


# --- Lecture du fichier --------------------------------------------------------------------------------------------

def _unzip(data: bytes, max_bytes: int) -> bytes:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = [n for n in archive.namelist() if n.lower().endswith(".csv")]
            if len(names) > 1:
                names = [n for n in names if "ledger" in n.lower()]
            if len(names) != 1:
                raise LedgerError("l'archive ne contient pas un seul fichier CSV de type « Registres »")
            with archive.open(names[0]) as handle:
                content = handle.read(max_bytes + 1)
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, OSError, EOFError):
        raise LedgerError("archive ZIP illisible") from None
    if len(content) > max_bytes:
        raise LedgerError("fichier trop volumineux une fois décompressé")
    return content


def _number(raw: str | None) -> Decimal:
    text = (raw or "").strip()
    if not _NUMBER.fullmatch(text):
        raise ValueError("nombre")
    try:
        return Decimal(text)
    except InvalidOperation:
        raise ValueError("nombre") from None


def _time(raw: str) -> str:
    at = datetime.fromisoformat(raw.strip())
    return (at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at.astimezone(timezone.utc)).isoformat()


def _header(names: list[str]) -> None:
    if all(name in names for name in REQUIRED):
        return
    if "ordertxid" in names or "pair" in names:
        raise LedgerError("c'est le fichier « Transactions » : exportez plutôt les « Registres » (Ledgers)")
    if len(names) == 1 and ";" in names[0]:
        raise LedgerError("le fichier a été modifié par un tableur : déposez celui de Kraken sans l'ouvrir ni l'enregistrer")
    raise LedgerError("ce n'est pas un historique Kraken : exportez les « Registres » (Ledgers) au format CSV")


def parse(data: bytes, max_bytes: int = 20 * 1024 * 1024) -> list[Entry]:
    """Lignes de l'historique, dans l'ordre du fichier. Une ligne sans txid est en attente : elle reviendra validée."""
    if data[:5] == b"%PDF-":
        raise LedgerError("c'est un PDF : choisissez le format CSV dans Kraken")
    if data[:4] == b"PK\x03\x04":
        data = _unzip(data, max_bytes)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise LedgerError("ce n'est pas un historique Kraken : exportez les « Registres » (Ledgers) au format CSV") from None
    reader = csv.reader(io.StringIO(text, newline=""))
    entries: list[Entry] = []
    seen: set[str] = set()
    try:
        names = [name.strip().lower() for name in next(reader, [])]
        _header(names)
        for values in reader:
            if not any(v.strip() for v in values):
                continue
            if len(values) != len(names):
                raise LedgerError(f"ligne {reader.line_num} illisible : le fichier est incomplet ou a été modifié")
            row = dict(zip(names, values))
            txid = row["txid"].strip()
            if not txid or txid in seen:
                continue
            seen.add(txid)
            try:
                entries.append(Entry(txid, row["refid"].strip(), _time(row["time"]), row["type"].strip().lower(),
                                     (row.get("subtype") or "").strip().lower(), row["asset"].strip().upper(),
                                     _number(row["amount"]), _number(row["fee"] or "0")))
            except ValueError:
                raise LedgerError(f"ligne {reader.line_num} illisible : date ou montant inattendu. Déposez le fichier de "
                                  "Kraken sans l'ouvrir dans un tableur") from None
            if not entries[-1].asset:
                raise LedgerError(f"ligne {reader.line_num} illisible : actif manquant")
            if len(entries) > MAX_ROWS:
                raise LedgerError(f"historique trop long (plus de {MAX_ROWS} lignes) : exportez-le en plusieurs périodes")
    except csv.Error:
        raise LedgerError("fichier CSV illisible") from None
    if not entries:
        raise LedgerError("l'historique est vide : vérifiez les dates choisies dans Kraken")
    return entries


# --- Base ------------------------------------------------------------------------------------------------------------

def store(conn: sqlite3.Connection, wallet_id: int, entries: list[Entry]) -> int:
    """Ajoute les lignes encore inconnues (plusieurs fichiers se complètent) ; renvoie leur nombre."""
    before = conn.total_changes
    conn.executemany(
        "INSERT OR IGNORE INTO kraken_ledger(wallet_id, txid, refid, at, type, subtype, asset, amount, fee) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(wallet_id, e.txid, e.refid, e.at, e.type, e.subtype, e.asset, str(e.amount), str(e.fee)) for e in entries])
    return conn.total_changes - before


def load(conn: sqlite3.Connection, wallet_id: int, until: str | None = None) -> list[Entry]:
    return [Entry(txid, refid, at, type_, subtype, asset, Decimal(amount), Decimal(fee),
                  None if price is None else Decimal(price))
            for txid, refid, at, type_, subtype, asset, amount, fee, price in conn.execute(
                "SELECT txid, refid, at, type, subtype, asset, amount, fee, price_eur FROM kraken_ledger "
                "WHERE wallet_id = ? AND (? IS NULL OR at <= ?) ORDER BY at, rowid", (wallet_id, until, until))]


def clear(conn: sqlite3.Connection, wallet_id: int) -> int:
    return conn.execute("DELETE FROM kraken_ledger WHERE wallet_id = ?", (wallet_id,)).rowcount


# --- Événements --------------------------------------------------------------------------------------------------------

def _kind(rows: list[Entry], amounts: dict[str, Decimal]) -> str:
    signs = {amount > 0 for amount in amounts.values()}
    if not amounts:
        return "internal"
    if len(signs) == 2:
        return "exchange"
    if any(r.type in _MOVES and r.subtype != "airdrop" for r in rows):
        return "move"
    return "income" if signs == {True} else "other"


def events(entries: list[Entry]) -> list[Event]:
    """Opérations dans l'ordre chronologique. Un retrait annulé (même refid, montants opposés) s'annule de lui-même."""
    groups: dict[str, list[Entry]] = defaultdict(list)
    for e in entries:
        if e.asset.partition(".")[0] not in IGNORED:
            groups[e.refid or e.txid].append(e)
    found = []
    for key, rows in groups.items():
        amounts: dict[str, Decimal] = defaultdict(Decimal)
        fees: dict[str, Decimal] = defaultdict(Decimal)
        prices: dict[str, Decimal] = {}
        for r in rows:
            name = symbol(r.asset)
            fees[name] += r.fee
            if r.subtype not in _INTERNAL:
                amounts[name] += r.amount
            if r.price_eur is not None:
                prices[name] = r.price_eur
        amounts = {name: amount for name, amount in amounts.items() if amount}
        found.append(Event(key, min(r.at for r in rows), _kind(rows, amounts), amounts,
                           {name: fee for name, fee in fees.items() if fee}, prices))
    return sorted(found, key=lambda e: e.at)            # tri stable : à la même seconde, l'ordre du fichier est gardé
