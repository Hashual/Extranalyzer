"""Ingestion des tickets de caisse : dédoublonnage, stockage, rattachement des tickets CB, relecture.

Aucune fonction ne valide : l'appelant possède la transaction (comme app.importer.service). La lecture d'un PDF peut
prendre une minute : `analyse` se fait donc à part, avant d'ouvrir la transaction qui en écrit le résultat.
"""
import hashlib
import re
import sqlite3
import tempfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TypeVar

from app.receipts.aisles import aisle_id, drop_unused_aisles, receipt_aisles
from app.receipts.base import ReceiptParser
from app.store.files import write_durable
from app.receipts.model import ParsedReceipt, ParserUnavailable, ReceiptParseError

T = TypeVar("T")
# Exécute une fonction dans sa propre transaction, validée à son retour, et rend son résultat.
InTransaction = Callable[[Callable[[sqlite3.Connection], T]], T]

STAMP_RE = re.compile(r"(\d{8}-\d{6})")
SLIP_PREFIX = "Ticket de CB"
NOT_SUPPORTED = "enseigne pas encore prise en charge"
INTERRUPTED = "lecture interrompue : utilisez « Relire les tickets »"
RESTORED = "fichier du ticket rétabli"
# Bornes d'un ticket crédible. Au-delà, SQLite lève des erreurs sans rapport avec une erreur de lecture (entier trop
# grand, NaN pris pour NULL) et les pages qui additionnent ces valeurs ne s'affichent plus.
MAX_CENTS = 100_000_000
MAX_QUANTITY = 1_000_000


@dataclass
class FileResult:
    name: str
    outcome: str                    # stored | slip | duplicate | ignored | rejected
    receipt_id: int | None = None
    status: str | None = None
    message: str | None = None


@dataclass
class Analysis:
    """Ce qu'un PDF contient, lu sans toucher à la base."""
    kind: str                           # receipt | cb_slip
    store: str | None = None            # enseigne qui a reconnu le fichier
    parsed: ParsedReceipt | None = None
    error: str | None = None            # sans `parsed` ni `error` : aucun lecteur pour ce ticket


def _euros(cents: int) -> str:
    return f"{abs(cents) // 100},{abs(cents) % 100:02d} €"


def _known(conn: sqlite3.Connection, sha: str) -> bool:
    return (conn.execute("SELECT 1 FROM receipts WHERE sha256=?", (sha,)).fetchone() is not None
            or conn.execute("SELECT 1 FROM receipt_slips WHERE sha256=?", (sha,)).fetchone() is not None)


def _tombstoned(conn: sqlite3.Connection, sha: str, message_id: str | None) -> bool:
    """Le fichier (ou son mail) appartient à un ticket supprimé : la relève ne le réimporte pas."""
    keys = [sha] + ([message_id] if message_id else [])
    marks = ",".join("?" * len(keys))
    return conn.execute(f"SELECT 1 FROM receipt_tombstones WHERE key IN ({marks})", keys).fetchone() is not None


def delete_receipt(conn: sqlite3.Connection, receipt_id: int) -> list[str] | None:
    """Supprime le ticket, ses lignes, paiements et tickets CB, et laisse des pierres tombales (empreinte du
    ticket, des tickets CB et identifiant du mail) pour que la relève ne le réimporte pas.

    Renvoie les fichiers PDF désormais orphelins (à effacer après validation), ou None si le ticket n'existe pas.
    """
    row = conn.execute("SELECT sha256, stored_path, message_id FROM receipts WHERE id=?", (receipt_id,)).fetchone()
    if row is None:
        return None
    sha, stored, message_id = row
    slips = conn.execute("SELECT sha256, stored_path FROM receipt_slips WHERE receipt_id=?", (receipt_id,)).fetchall()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    marks = [(sha, "sha256")] + [(s, "sha256") for s, _ in slips] + ([(message_id, "message_id")] if message_id else [])
    conn.executemany("INSERT OR IGNORE INTO receipt_tombstones(key, kind, origin_sha, deleted_at) VALUES (?, ?, ?, ?)",
                     [(key, kind, sha, now) for key, kind in marks])
    aisles = receipt_aisles(conn, receipt_id)
    conn.execute("DELETE FROM receipt_lines WHERE receipt_id=?", (receipt_id,))
    drop_unused_aisles(conn, aisles)
    conn.execute("DELETE FROM receipt_payments WHERE receipt_id=?", (receipt_id,))
    conn.execute("DELETE FROM receipt_slips WHERE receipt_id=?", (receipt_id,))
    conn.execute("DELETE FROM receipts WHERE id=?", (receipt_id,))
    paths = [stored] + [path for _, path in slips]
    return [p for p in dict.fromkeys(paths)
            if not conn.execute("SELECT 1 FROM receipts WHERE stored_path=? UNION ALL "
                                "SELECT 1 FROM receipt_slips WHERE stored_path=?", (p, p)).fetchone()]


def to_analyse(conn: sqlite3.Connection, data: bytes, *, origin: str, message_id: str | None = None) -> bool:
    """`ingest_file` aura besoin de lire ce fichier : ni doublon, ni ticket supprimé."""
    sha = hashlib.sha256(data).hexdigest()
    return not (_known(conn, sha) or (origin == "imap" and _tombstoned(conn, sha, message_id)))


def _parse(parser: ReceiptParser, pdf: Path) -> tuple[ParsedReceipt | None, str | None]:
    """(ticket, None) ou (None, message d'erreur)."""
    try:
        return parser.parse(pdf), None
    except ReceiptParseError as exc:
        return None, str(exc)
    except ParserUnavailable:
        raise
    except Exception as exc:        # noqa: BLE001 - un lecteur ne doit jamais interrompre toute une relève
        return None, f"lecture impossible ({type(exc).__name__})"


def analyse(data: bytes, filename: str, parsers: list[ReceiptParser], store: str | None = None) -> Analysis:
    """Lit le PDF avec le premier lecteur qui le reconnaît ; sans lecteur, le nom du fichier décide de sa nature.

    `store` : enseigne annoncée par le libellé du mail ; son lecteur est essayé même s'il n'a rien reconnu en première
    page, et son message d'erreur explique alors pourquoi le ticket n'est pas lu.
    """
    fallback = "cb_slip" if filename.startswith(SLIP_PREFIX) else "receipt"
    if not parsers:
        return Analysis(fallback)
    # ignore_cleanup_errors : sous Windows, un processus d'analyse qu'on vient d'arrêter peut encore tenir le fichier
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        probe = Path(tmp) / "probe.pdf"
        probe.write_bytes(data)
        own = next((p for p in parsers if p.store == store), None) if fallback == "receipt" else None
        failure = None
        for parser in parsers:
            try:
                kind = parser.kind(probe)
            except ReceiptParseError as exc:    # lecture abandonnée : `parse` échouerait aussi, après la même attente
                failure = str(exc)
                if parser is own:
                    return Analysis(fallback, error=failure)
                continue
            if kind == "receipt":
                return Analysis(kind, parser.store, *_parse(parser, probe))
            if kind:
                return Analysis(kind, parser.store)
        if own is not None:
            return Analysis(fallback, None, *_parse(own, probe))
    return Analysis(fallback, error=None if store else failure)


def _check(parsed: ParsedReceipt) -> None:
    """Refuse avant toute écriture un ticket que la base ou l'affichage ne supporterait pas."""
    amounts = [parsed.total_cents, *(p.amount_cents for p in parsed.payments)]
    for line in parsed.lines:
        amounts += [line.amount_cents, line.unit_cents or 0]
    # « pas inférieur » plutôt que « supérieur » : NaN aussi est refusé
    if any(abs(a) > MAX_CENTS for a in amounts) or any(not abs(x.quantity) <= MAX_QUANTITY for x in parsed.lines):
        raise ReceiptParseError("montant ou quantité invraisemblable")
    try:
        "".join([parsed.shop, *(x.aisle + x.label for x in parsed.lines)]).encode()
    except UnicodeEncodeError:
        raise ReceiptParseError("texte illisible") from None


def write_parsed(conn: sqlite3.Connection, receipt_id: int, parsed: ParsedReceipt) -> None:
    """Remplace lignes et paiements ; les totaux doivent concorder (contrôles bloquants).

    Chaque ligne est rattachée au rayon de l'enseigne du ticket (créé sans famille s'il est inconnu).
    """
    _check(parsed)
    for amounts in ([line.amount_cents for line in parsed.lines], [p.amount_cents for p in parsed.payments]):
        gap = sum(amounts) - parsed.total_cents
        if gap:
            raise ReceiptParseError(f"écart de {_euros(gap)}")
    store = conn.execute("SELECT store FROM receipts WHERE id=?", (receipt_id,)).fetchone()[0]
    former_aisles = receipt_aisles(conn, receipt_id)
    conn.execute("DELETE FROM receipt_lines WHERE receipt_id=?", (receipt_id,))
    conn.execute("DELETE FROM receipt_payments WHERE receipt_id=?", (receipt_id,))
    lines = [(receipt_id, i, aisle_id(conn, store, line.aisle), line.label, line.quantity, line.unit_cents,
              line.amount_cents, line.kind) for i, line in enumerate(parsed.lines)]
    conn.executemany(
        "INSERT INTO receipt_lines(receipt_id, rank, aisle_id, label, quantity, unit_cents, amount_cents, kind) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", lines)
    drop_unused_aisles(conn, former_aisles)
    conn.executemany(
        "INSERT INTO receipt_payments(receipt_id, rank, method, amount_cents) VALUES (?, ?, ?, ?)",
        [(receipt_id, i, p.method, p.amount_cents) for i, p in enumerate(parsed.payments)])


def _set_error(conn: sqlite3.Connection, receipt_id: int, message: str) -> None:
    conn.execute("UPDATE receipts SET status='error', message=? WHERE id=?", (message, receipt_id))


def _save(conn: sqlite3.Connection, receipt_id: int, parsed: ParsedReceipt | None,
          error: str | None) -> tuple[str, str | None]:
    """Écrit le résultat d'une lecture : (statut, message). Un échec met le ticket en `error`."""
    if parsed is not None:
        try:
            write_parsed(conn, receipt_id, parsed)      # une erreur sqlite3 se propage : le message sera rejoué
        except ReceiptParseError as exc:
            error = str(exc)
    if parsed is None or error is not None:
        _set_error(conn, receipt_id, error)
        return "error", error
    conn.execute("UPDATE receipts SET status='ok', message=NULL, shop=?, purchased_at=?, total_cents=? "
                 "WHERE id=?", (parsed.shop, parsed.purchased_at.isoformat(timespec="seconds"),
                                parsed.total_cents, receipt_id))
    return "ok", None


def _restore(stored: Path, data: bytes, sha: str) -> bool:
    """Réécrit le PDF d'un ticket déjà connu s'il manque ou s'il est abîmé (coupure de courant)."""
    if stored.is_file() and hashlib.sha256(stored.read_bytes()).hexdigest() == sha:
        return False
    stored.parent.mkdir(parents=True, exist_ok=True)
    write_durable(stored, data)
    return True


def ingest_file(conn: sqlite3.Connection, data: bytes, filename: str, receipts_dir: Path,
                parsers: list[ReceiptParser], *, origin: str, store: str | None = None,
                message_id: str | None = None, analysis: Analysis | None = None) -> FileResult:
    """Range un PDF reçu. `analysis` : lecture déjà faite ; à défaut elle a lieu ici, donc dans la transaction."""
    sha = hashlib.sha256(data).hexdigest()
    stored = receipts_dir / f"{sha}.pdf"
    if _known(conn, sha):
        return FileResult(filename, "duplicate", message=RESTORED if _restore(stored, data, sha) else None)
    if origin == "imap" and _tombstoned(conn, sha, message_id):
        return FileResult(filename, "ignored", message="ticket supprimé")
    if analysis is None:
        analysis = analyse(data, filename, parsers, store)
    store = store or analysis.store
    if store is None:
        return FileResult(filename, "rejected", message=analysis.error or NOT_SUPPORTED)
    match = STAMP_RE.search(filename)
    stamp = match.group(1) if match else None

    if origin == "upload":      # dépôt explicite : l'utilisateur rajoute le ticket, la suppression est levée
        conn.execute("DELETE FROM receipt_tombstones WHERE key=? OR origin_sha=?", (sha, sha))

    receipts_dir.mkdir(parents=True, exist_ok=True)
    write_durable(stored, data)

    if analysis.kind == "cb_slip":
        receipt = None
        if stamp:
            receipt = conn.execute("SELECT id FROM receipts WHERE stamp=? ORDER BY id LIMIT 1",
                                   (stamp,)).fetchone()
        conn.execute("INSERT INTO receipt_slips(sha256, stored_path, stamp, receipt_id) VALUES (?, ?, ?, ?)",
                     (sha, stored.name, stamp, receipt[0] if receipt else None))
        return FileResult(filename, "slip", receipt[0] if receipt else None)

    if message_id and conn.execute("SELECT 1 FROM receipts WHERE message_id=?", (message_id,)).fetchone():
        message_id = None       # un mail avec plusieurs tickets : l'identifiant reste sur le premier
    imported_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT INTO receipts(store, stamp, sha256, stored_path, origin, message_id, status, imported_at) "
        "VALUES (?, ?, ?, ?, ?, ?, 'pending_parser', ?)",
        (store, stamp, sha, stored.name, origin, message_id, imported_at))
    receipt_id = cur.lastrowid
    status, message = "pending_parser", None
    if analysis.parsed is not None or analysis.error is not None:
        status, message = _save(conn, receipt_id, analysis.parsed, analysis.error)
    if stamp:
        conn.execute("UPDATE receipt_slips SET receipt_id=? WHERE stamp=? AND receipt_id IS NULL",
                     (receipt_id, stamp))
    return FileResult(filename, "stored", receipt_id, status, message)


def reread_each(in_transaction: InTransaction, receipts_dir: Path, parsers: list[ReceiptParser],
                only_pending: bool = False, should_stop: Callable[[], bool] = lambda: False) -> Counter:
    """Relit les tickets conservés (tous, ou seulement `pending_parser`) avec le lecteur de leur enseigne.

    Une transaction courte par ticket, jamais pendant la lecture du PDF : le reste de l'application continue d'écrire.
    Renvoie le nombre de tickets par statut obtenu ('ok', 'error') ; une enseigne sans lecteur est ignorée.
    """
    by_store = {p.store: p for p in parsers}
    sql = "SELECT id, store, stored_path, status FROM receipts"
    if only_pending:
        sql += " WHERE status='pending_parser'"
    counts: Counter = Counter()
    for receipt_id, store, stored_path, before in in_transaction(
            lambda conn: conn.execute(sql + " ORDER BY id").fetchall()):
        parser = by_store.get(store)
        if parser is None:
            continue
        if should_stop():
            break
        # Un ticket en attente est relu à chaque démarrage : noté en erreur d'avance, il ne l'est qu'une fois si sa
        # lecture emporte l'application avec elle.
        if before == "pending_parser":
            in_transaction(lambda conn: _set_error(conn, receipt_id, INTERRUPTED))
        try:
            result = _parse(parser, receipts_dir / stored_path)
        except ParserUnavailable:
            if before == "pending_parser":
                in_transaction(lambda conn: conn.execute(
                    "UPDATE receipts SET status='pending_parser', message=NULL WHERE id=?", (receipt_id,)))
            raise

        def save(conn: sqlite3.Connection) -> str | None:
            if conn.execute("SELECT 1 FROM receipts WHERE id=?", (receipt_id,)).fetchone() is None:
                return None         # supprimé pendant la lecture
            return _save(conn, receipt_id, *result)[0]
        status = in_transaction(save)
        if status:
            counts[status] += 1
    return counts


def reread(conn: sqlite3.Connection, receipts_dir: Path, parsers: list[ReceiptParser],
           only_pending: bool = False) -> Counter:
    """`reread_each` dans la transaction de l'appelant."""
    return reread_each(lambda fn: fn(conn), receipts_dir, parsers, only_pending)
