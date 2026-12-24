"""Relève IMAP (Gmail, lecture seule) des tickets de caisse.

Gmail n'est jamais modifié : `select(readonly=True)` et `BODY.PEEK[]` ; aucun drapeau, aucune copie,
aucune suppression. Aucun journal ne contient d'adresse, de mot de passe ni de contenu de ticket.

L'expéditeur est arbitraire : un mail trop gros ou illisible est ignoré et signalé, et la relève passe au suivant.
Seule une panne passagère (réseau, base, disque) arrête un passage ; le message sera alors rejoué.
"""
import contextlib
import email.feedparser
import email.message
import email.policy
import imaplib
import logging
import sqlite3
import ssl
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TypeVar

from app.config import MailSettings
from app.receipts.base import ReceiptParser
from app.receipts.service import Analysis, analyse, ingest_file, to_analyse
from app.store.db import transactional

log = logging.getLogger(__name__)

T = TypeVar("T")
Write = Callable[[Callable[[sqlite3.Connection], T]], T]

HOST, PORT, TIMEOUT_S = "imap.gmail.com", 993, 60
MAX_ERROR_LEN = 160
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024   # un ticket fait quelques centaines de Ko ; au-delà : ignoré
# Un mail se décode en plusieurs copies en mémoire : borné dès le téléchargement. Une pièce jointe de la taille
# maximale en pèse 14 une fois encodée.
MAX_MESSAGE_BYTES = 15 * 1024 * 1024
# Un mail de caisse porte un ou deux PDF. Un PDF hostile peut coûter une minute de lecture, et un seul mail en contenir
# des milliers : au-delà, les suivants sont ignorés et signalés.
MAX_PDFS = 50
# Le module email crée un objet par ligne et par partie, et son analyse d'un en-tête ralentit plus que
# proportionnellement à sa longueur : un mail sous la taille permise pouvait encore épuiser la mémoire du conteneur ou
# occuper la relève pendant des heures, puis recommencer à chaque démarrage. 15 Mo de base64 font 260 000 lignes.
MAX_LINES = 300_000
MAX_PARTS = 1000
MAX_HEADER = 2048
MAX_HEADERS = 64 * 1024                   # total du message
# Seuls en-têtes interprétés ici : les autres (signatures DKIM, relais) peuvent être longs, ils restent du texte.
PARSED_HEADERS = {"content-type", "content-disposition", "content-transfer-encoding", "message-id", "mime-version"}
TOO_BIG = "message trop volumineux ignoré"
TOO_MANY = f"message de plus de {MAX_PDFS} PDF : les suivants sont ignorés"
UNREADABLE = "message illisible ignoré"


@dataclass
class FetchedMessage:
    label: str
    store: str
    uidvalidity: int
    uid: int
    message_id: str | None
    attachments: list[tuple[str, bytes]]        # (nom, contenu) des PDF seulement


class MailboxError(Exception):
    """Libellé inaccessible (absent, refusé) : n'arrête pas les autres libellés."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _pdf_attachments(msg: email.message.EmailMessage) -> list[tuple[str, bytes]]:
    found = []
    for part in msg.walk():
        name = part.get_filename() or ""
        if part.is_multipart() or not (name.lower().endswith(".pdf") or part.get_content_type() == "application/pdf"):
            continue
        payload = part.get_payload(decode=True)
        if payload and len(payload) > MAX_ATTACHMENT_BYTES:     # expéditeur arbitraire : pas d'analyse d'un PDF géant
            log.warning("pièce jointe PDF ignorée : %d octets (maximum %d)", len(payload), MAX_ATTACHMENT_BYTES)
            continue
        if payload:
            found.append((name or "ticket.pdf", payload))
    return found


def _select(imap, label: str) -> int:
    """Ouvre le libellé en lecture seule et renvoie son UIDVALIDITY."""
    typ, _ = imap.select(f'"{label}"', readonly=True)
    if typ != "OK":
        raise MailboxError("libellé introuvable")
    _, data = imap.response("UIDVALIDITY")
    try:
        return int(data[0])
    except (TypeError, ValueError, IndexError):
        raise MailboxError("UIDVALIDITY illisible") from None


def _new_uids(imap, last: int) -> list[int]:
    typ, data = imap.uid("SEARCH", f"UID {last + 1}:*")
    if typ != "OK":
        raise MailboxError("recherche refusée")
    # Pour une plage vide, le serveur renvoie quand même le dernier message : on ignore les UID <= last.
    return sorted(u for u in map(int, (data[0] or b"").split()) if u > last)


def _fetch_raw(imap, uid: int) -> bytes:
    """Le message, ou ses MAX_MESSAGE_BYTES + 1 premiers octets : un de plus que permis suffit à le savoir trop gros."""
    typ, data = imap.uid("FETCH", str(uid), f"(BODY.PEEK[]<0.{MAX_MESSAGE_BYTES + 1}>)")
    if typ == "OK":
        for item in data:
            if isinstance(item, tuple):
                return item[1]
    raise MailboxError("lecture du message refusée")


def _bounded_parser() -> email.feedparser.BytesFeedParser:
    """Analyseur d'un seul message ; ValueError au-delà des bornes de parties et d'en-têtes."""
    parts = headers = 0

    def part(policy) -> email.message.EmailMessage:
        nonlocal parts
        parts += 1
        if parts > MAX_PARTS:
            raise ValueError("trop de parties")
        return email.message.EmailMessage(policy)

    class Policy(email.policy.EmailPolicy):
        def header_source_parse(self, sourcelines):
            nonlocal headers
            if sourcelines[0].partition(":")[0].strip().lower() in PARSED_HEADERS:
                size = sum(map(len, sourcelines))
                headers += size
                if size > MAX_HEADER or headers > MAX_HEADERS:
                    raise ValueError("en-têtes trop longs")
            return super().header_source_parse(sourcelines)

    return email.feedparser.BytesFeedParser(part, policy=Policy())


def _parse_message(raw: bytes) -> tuple[str | None, list[tuple[str, bytes]]]:
    """(Message-ID, PDF joints). Donné par morceaux : `message_from_bytes` demanderait deux fois plus de mémoire."""
    if raw.count(b"\n") + raw.count(b"\r") - raw.count(b"\r\n") > MAX_LINES:
        raise ValueError("trop de lignes")
    parser = _bounded_parser()
    for start in range(0, len(raw), 65536):
        parser.feed(raw[start:start + 65536])
    msg = parser.close()
    return (msg["Message-ID"] or "").strip() or None, _pdf_attachments(msg)


def _open_message(raw: bytes) -> tuple[str | None, list[tuple[str, bytes]], str | None]:
    """(Message-ID, PDF joints, raison d'ignorer le message ou une partie de ses PDF)."""
    if len(raw) > MAX_MESSAGE_BYTES:
        return None, [], TOO_BIG
    try:
        message_id, pdfs = _parse_message(raw)
        return message_id, pdfs[:MAX_PDFS], TOO_MANY if len(pdfs) > MAX_PDFS else None
    except Exception as exc:        # noqa: BLE001 - mail quelconque : le module email lève de tout, même RecursionError
        log.warning("mail illisible : %s", type(exc).__name__)
        return None, [], UNREADABLE


def fetch_new(cfg: MailSettings, state: dict[str, tuple[int | None, int]], connect=imaplib.IMAP4_SSL,
              errors: dict[str, str] | None = None,
              should_stop: Callable[[], bool] = lambda: False) -> Iterator[FetchedMessage]:
    """Messages nouveaux de chaque libellé, un par un (mémoire bornée), jusqu'à ce que `should_stop` le demande.

    `state` : {libellé: (uidvalidity connue, dernier UID traité)}. Un libellé inaccessible est noté dans
    `errors` (si fourni) et le suivant est traité ; une erreur de connexion se propage. Un message ignoré y est noté
    aussi, et rendu sans pièce jointe pour que la relève avance.
    """
    imap = connect(HOST, PORT, ssl_context=ssl.create_default_context(), timeout=TIMEOUT_S)
    try:
        imap.login(cfg.user, cfg.app_password)
        for label, store in cfg.labels:
            if should_stop():
                return
            known_validity, last = state.get(label, (None, 0))
            try:
                validity = _select(imap, label)
                if known_validity is not None and known_validity != validity:
                    last = 0            # les UID ont été renumérotés : on repart de zéro
                for uid in _new_uids(imap, last):
                    if should_stop():
                        return
                    message_id, attachments, skipped = _open_message(_fetch_raw(imap, uid))
                    if skipped and errors is not None:
                        errors[label] = skipped
                    yield FetchedMessage(label, store, validity, uid, message_id, attachments)
            except MailboxError as exc:
                if errors is None:
                    raise
                errors[label] = str(exc)
    finally:
        try:
            imap.logout()
        except Exception:       # noqa: BLE001 - la fermeture ne doit pas masquer l'erreur d'origine
            pass


def _short_error(exc: BaseException, cfg: MailSettings) -> str:
    text = " ".join(str(exc).split())
    for secret in (cfg.user, cfg.app_password):
        if secret:
            text = text.replace(secret, "***")
    return f"{type(exc).__name__}: {text}"[:MAX_ERROR_LEN]


def _read_state(conn: sqlite3.Connection) -> dict[str, tuple[int | None, int]]:
    return {label: (validity, last)
            for label, validity, last in conn.execute("SELECT label, uidvalidity, last_uid FROM mail_sync")}


def _prepare(cfg: MailSettings, now: str) -> Callable[[sqlite3.Connection], dict[str, tuple[int | None, int]]]:
    def run(conn: sqlite3.Connection):
        for label, store in cfg.labels:
            conn.execute("INSERT INTO mail_sync(label, store, last_attempt_at) VALUES (?, ?, ?) "
                         "ON CONFLICT(label) DO UPDATE SET store=excluded.store, "
                         "last_attempt_at=excluded.last_attempt_at", (label, store, now))
        return _read_state(conn)
    return transactional(run)


def _known_message(conn: sqlite3.Connection, msg: FetchedMessage) -> bool:
    """Mail déjà relevé, ou dont le ticket a été supprimé."""
    return msg.message_id is not None and conn.execute(
        "SELECT 1 FROM receipts WHERE message_id=? UNION ALL SELECT 1 FROM receipt_tombstones WHERE key=?",
        (msg.message_id, msg.message_id)).fetchone() is not None


def _analyse_message(msg: FetchedMessage, write: Write, parsers: list[ReceiptParser]) -> list[Analysis | None]:
    """Lit les PDF du message avant d'ouvrir la transaction qui les rangera ; None pour ceux qui ne le seront pas."""
    def wanted(conn: sqlite3.Connection) -> list[bool]:
        known = _known_message(conn, msg)
        return [not known and to_analyse(conn, data, origin="imap", message_id=msg.message_id)
                for _, data in msg.attachments]
    return [analyse(data, name, parsers, msg.store) if new else None
            for (name, data), new in zip(msg.attachments, write(wanted))]


def _ingest_message(msg: FetchedMessage, receipts_dir: Path, parsers: list[ReceiptParser],
                    analyses: list[Analysis | None],
                    should_stop: Callable[[], bool]) -> Callable[[sqlite3.Connection], int | None]:
    """Une transaction par message : ses pièces jointes et l'avancement de `last_uid` réussissent ensemble.

    Rend le nombre de fichiers rangés, -1 pour un message déjà connu, None si la relève a été arrêtée. L'arrêt est
    testé sous le verrou d'écriture : une relève arrêtée ne défait jamais une remise à zéro (`reset_state`).
    """
    def run(conn: sqlite3.Connection) -> int | None:
        if should_stop():
            return None
        files = 0
        known = _known_message(conn, msg)
        if not known:
            for (name, data), analysis in zip(msg.attachments, analyses):
                result = ingest_file(conn, data, name, receipts_dir, parsers, origin="imap",
                                     store=msg.store, message_id=msg.message_id, analysis=analysis)
                files += result.outcome in ("stored", "slip")
        conn.execute("UPDATE mail_sync SET last_uid=?, uidvalidity=? WHERE label=?",
                     (msg.uid, msg.uidvalidity, msg.label))
        return -1 if known else files
    return transactional(run)


def _finish(cfg: MailSettings, now: str, label_errors: dict[str, str], global_error: str | None,
            should_stop: Callable[[], bool]) -> Callable[[sqlite3.Connection], None]:
    def run(conn: sqlite3.Connection) -> None:
        if should_stop():           # passage inachevé, peut-être sur une boîte qui n'est plus la bonne
            return
        for label, _ in cfg.labels:
            error = global_error or label_errors.get(label)
            if error:
                conn.execute("UPDATE mail_sync SET last_error=?, last_attempt_at=? WHERE label=?",
                             (error, now, label))
            else:
                conn.execute("UPDATE mail_sync SET last_error=NULL, last_success_at=?, last_attempt_at=? "
                             "WHERE label=?", (now, now, label))
    return transactional(run)


def sync_once(cfg: MailSettings, write: Write, receipts_dir: Path, parsers: list[ReceiptParser],
              connect=imaplib.IMAP4_SSL, *, should_stop: Callable[[], bool] = lambda: False) -> dict:
    """Un passage de relève. Ne lève jamais d'erreur de réseau ou d'IMAP : elle est inscrite dans mail_sync.

    `should_stop` : abandonne le passage avant le message suivant ; une reconnexion reprendra au même endroit.
    """
    now = _now()
    state = write(_prepare(cfg, now))
    messages = files = 0
    label_errors: dict[str, str] = {}
    global_error = None
    try:
        # closing : la connexion IMAP se ferme aussitôt, même si la boucle s'interrompt
        with contextlib.closing(fetch_new(cfg, state, connect, label_errors, should_stop)) as inbox:
            for msg in inbox:
                try:
                    analyses = _analyse_message(msg, write, parsers)
                    count = write(_ingest_message(msg, receipts_dir, parsers, analyses, should_stop))
                except (sqlite3.Error, OSError):        # panne passagère : ce message sera rejoué
                    raise
                except Exception as exc:    # noqa: BLE001 - rejouer ce message bloquerait la relève pour toujours
                    log.warning("mail ignoré : %s", type(exc).__name__)
                    label_errors[msg.label] = UNREADABLE
                    empty = replace(msg, message_id=None, attachments=[])
                    count = write(_ingest_message(empty, receipts_dir, parsers, [], should_stop))
                if count is None:
                    break
                if count >= 0:
                    messages += 1
                    files += count
    except (imaplib.IMAP4.error, OSError, ssl.SSLError, sqlite3.Error) as exc:
        global_error = _short_error(exc, cfg)
    except Exception as exc:        # noqa: BLE001 - la relève ne doit jamais lever ; l'échec est visible dans mail_sync
        log.exception("relève des tickets interrompue")
        global_error = _short_error(exc, cfg)
    write(_finish(cfg, _now(), label_errors, global_error, should_stop))
    error = global_error or next(iter(label_errors.values()), None)
    if error:
        log.warning("relève des tickets : %s", error)
    return {"messages": messages, "files": files, "error": error}


class MailSyncThread(threading.Thread):
    """Relève au démarrage puis toutes les `interval_min` minutes ; `trigger()` force un passage."""

    def __init__(self, cfg: MailSettings, write: Write, receipts_dir: Path, parsers: list[ReceiptParser],
                 connect=imaplib.IMAP4_SSL, lock=None):
        super().__init__(daemon=True, name="mailsync")
        self._cfg, self._write, self._dir, self._parsers, self._connect = cfg, write, receipts_dir, parsers, connect
        # un seul passage à la fois ; `lock` partagé : aussi entre l'ancienne et la nouvelle relève d'une reconnexion
        self._lock = lock or threading.Lock()
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._passed = threading.Event()
        self.last_result: dict | None = None

    def run_once(self) -> dict:
        with self._lock:
            # relève arrêtée (déconnexion, remplacement) pendant l'attente du verrou : aucun passage de plus
            # avec les anciens identifiants
            if self._stopping.is_set():
                return {"messages": 0, "files": 0, "error": None}
            return sync_once(self._cfg, self._write, self._dir, self._parsers, self._connect,
                             should_stop=self._stopping.is_set)

    def reset_state(self) -> None:
        """Oublie où en était la relève : les UID d'une boîte ne valent rien dans une autre, même si leur UIDVALIDITY
        coïncide. Relire une boîte ne double rien (dédoublonnage par Message-ID et par empreinte)."""
        self._write(transactional(lambda conn: conn.execute(
            "UPDATE mail_sync SET uidvalidity=NULL, last_uid=0, last_success_at=NULL, last_error=NULL")))

    def run(self) -> None:
        while not self._stopping.is_set():
            try:
                self.last_result = self.run_once()
            except Exception as exc:        # noqa: BLE001 - le fil de fond ne doit jamais mourir
                log.warning("relève des tickets interrompue : %s", type(exc).__name__)
            self._passed.set()
            self._wake.wait(self._cfg.interval_min * 60)
            self._wake.clear()

    def trigger(self) -> None:
        self._wake.set()

    def wait_pass(self, timeout: float) -> bool:
        """Attend la fin d'un passage (pour les tests) ; consomme le signal."""
        done = self._passed.wait(timeout)
        self._passed.clear()
        return done

    def stop(self) -> None:
        self._stopping.set()
        self._wake.set()
