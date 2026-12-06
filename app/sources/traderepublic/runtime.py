"""Trade Republic dans l'application : connexion confirmée sur le téléphone, session enregistrée, actualisation
manuelle ou planifiée.

Chaque enveloppe (PEA, CTO) est une ligne de `wallets` (`provider = 'traderepublic'`) : relevés et positions sont
ceux des portefeuilles Solana. La session est renouvelée juste avant chaque actualisation, sans autre appel de
maintien ; les cookies renouvelés sont réenregistrés (Trade Republic peut changer `tr_refresh`). Les appels réseau se
font hors du verrou d'écriture.

Le fichier de session (`{"phone", "device_id", "cookies"}`, mode 600, écriture atomique) n'est jamais renvoyé ni
journalisé ; le PIN n'est jamais conservé ; le téléphone n'est exposé que par ses 2 derniers chiffres.
"""
import json
import logging
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from app.sources.enablebanking.link import Runner
from app.sources.solana import wallets
from app.sources.solana.runtime import RefreshBusy, RefreshSummary
from app.sources.traderepublic.client import LOGIN_TIMEOUT_S, AuthClient, HttpTransport, LoginRejected, Session, \
    SessionExpired, Stream, TRError, VersionRejected, WsConnector, urllib_http, websockets_connector
from app.sources.traderepublic.holdings import read_all, securities_accounts

log = logging.getLogger(__name__)

PROVIDER = "traderepublic"
ADDRESSES = {"pea": "traderepublic:pea", "cto": "traderepublic:cto"}
LABELS = {"pea": "Trade Republic PEA", "cto": "Trade Republic CTO"}
PENDING_TTL_S = 600        # processus de connexion en attente (code d'authentificateur compris) oublié après ce délai

PHONE_RE = re.compile(r"\+[1-9][0-9]{7,14}")
PIN_RE = re.compile(r"[0-9]{4}")
CODE_RE = re.compile(r"[0-9]{6}")

TIMEOUT_MESSAGE = "confirmation non reçue, recommencez"
REJECTED_MESSAGE = "numéro ou PIN refusé par Trade Republic"
CODE_REJECTED_MESSAGE = "code refusé par Trade Republic"
FAILED_MESSAGE = "connexion refusée ou expirée, recommencez"
INCOMPLETE_MESSAGE = "connexion incomplète, recommencez"
EXPIRED_MESSAGE = "session expirée : reconnectez Trade Republic"
VERSION_MESSAGE = "Trade Republic a refusé la version de l'application : mise à jour d'Extranalyzer nécessaire"
NO_ACCOUNT_MESSAGE = "réponse inattendue de Trade Republic (comptes introuvables)"
MISSING_ACCOUNT_MESSAGE = "compte introuvable chez Trade Republic"


class NotConfigured(RuntimeError):
    pass


class LoginInvalid(ValueError):
    """Numéro, PIN ou code mal formé (message destiné à l'utilisateur, sans la saisie)."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _start_daemon(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, name="actualisation-traderepublic", daemon=True).start()


def _committed(fn):
    def run(conn):
        result = fn(conn)
        conn.commit()
        return result
    return run


def wallet_ids(conn: sqlite3.Connection) -> dict[str, int]:
    """Portefeuilles Trade Republic existants, par enveloppe (`{"pea": id, "cto": id}`)."""
    by_address = {address: kind for kind, address in ADDRESSES.items()}
    return {by_address[address]: i for i, address in
            conn.execute("SELECT id, address FROM wallets WHERE provider = ?", (PROVIDER,)) if address in by_address}


def ensure_wallets(conn: sqlite3.Connection, now: str, kinds: Iterable[str]) -> dict[str, int]:
    """Portefeuille de chaque enveloppe demandée, créé s'il manque (sans catégorie d'épargne)."""
    found = wallet_ids(conn)
    for kind in kinds:
        if kind not in found:
            found[kind] = conn.execute(
                "INSERT INTO wallets(address, label, savings_category_id, created_at, provider) "
                "VALUES (?, ?, NULL, ?, ?)", (ADDRESSES[kind], LABELS[kind], now, PROVIDER)).lastrowid
    return {kind: found[kind] for kind in kinds}


def normalize_phone(raw: str) -> str:
    """Numéro au format international : `06 12 34 56 78` → `+33612345678`, `0033…` → `+33…`. LoginInvalid sinon."""
    phone = re.sub(r"[\s.\-()]", "", raw or "")
    if phone.startswith("00"):
        phone = "+" + phone[2:]
    elif re.fullmatch(r"0[1-9][0-9]{8}", phone):
        phone = "+33" + phone[1:]
    if not PHONE_RE.fullmatch(phone):
        raise LoginInvalid("numéro de téléphone invalide")
    return phone


@dataclass
class _Login:
    """Processus de connexion en attente : le même AuthClient garde les cookies du processus jusqu'au bout."""
    client: AuthClient
    process_id: str
    phone: str
    device_id: str
    started: datetime


@dataclass
class _Stored:
    phone: str
    device_id: str
    session: Session


def _read_session_file(path: Path | None) -> _Stored | None:
    if path is None or not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        phone, device_id = data["phone"], data["device_id"]
        session = Session.from_json(data)
        if isinstance(phone, str) and PHONE_RE.fullmatch(phone) and isinstance(device_id, str) and device_id \
                and session.cookies:
            return _Stored(phone, device_id, session)
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as exc:
        log.warning("session Trade Republic enregistrée illisible (%s)", type(exc).__name__)
        return None
    log.warning("session Trade Republic enregistrée incomplète : ignorée")
    return None


class TradeRepublicRuntime:
    def __init__(self, read: Runner, write: Runner, http: HttpTransport = urllib_http,
                 connector: WsConnector = websockets_connector, clock: Callable[[], datetime] = _utc_now,
                 session_file: Path | None = None, spawn: Callable[[Callable[[], None]], None] = _start_daemon):
        self._read, self._write, self._clock, self._spawn = read, write, clock, spawn
        self._http, self._connector, self._session_file = http, connector, session_file
        self._guard = threading.Lock()       # état de connexion et fichier de session (réseau de connexion compris)
        self._lock = threading.Lock()        # une seule actualisation à la fois
        self._pending: _Login | None = None
        self._message: str | None = None
        stored = _read_session_file(session_file)
        self._session = stored.session if stored else None
        self._phone = stored.phone if stored else None
        self._device_id = stored.device_id if stored else None
        self._status = "linked" if stored else "unlinked"     # renouvelée au premier tour planifié ou au bouton

    # --- état ------------------------------------------------------------------------------------------------

    def _expire_pending(self) -> None:
        """Délais de connexion : confirmation sur le téléphone en 120 s, processus oublié après 600 s. Jamais d'état
        d'attente sans processus (il ne pourrait plus expirer)."""
        login = self._pending
        if login is None:
            if self._status in ("pending", "authenticator_required"):
                self._fail(TIMEOUT_MESSAGE)
            return
        elapsed = (self._clock() - login.started).total_seconds()
        if elapsed > PENDING_TTL_S or (self._status == "pending" and elapsed > LOGIN_TIMEOUT_S):
            self._fail(TIMEOUT_MESSAGE)

    def _fail(self, message: str) -> None:
        self._pending, self._status, self._message = None, "failed", message

    def _state(self) -> dict:
        phone = self._pending.phone if self._pending else self._phone
        return {"status": self._status, "phone_tail": phone[-2:] if phone else None, "message": self._message}

    def state(self) -> dict:
        with self._guard:
            self._expire_pending()
            return self._state()

    # --- fichier de session ----------------------------------------------------------------------------------

    def _save(self, phone: str, device_id: str, session: Session) -> None:
        """Écriture atomique, mode 600 (comme `kraken.key`) ; rien n'est écrit sans emplacement configuré."""
        if self._session_file is None:
            return
        tmp = self._session_file.with_name(self._session_file.name + ".tmp")
        try:
            tmp.unlink(missing_ok=True)      # jamais un .tmp préexistant aux droits plus larges
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"phone": phone, "device_id": device_id, **session.to_json()}, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self._session_file)
        except OSError:
            tmp.unlink(missing_ok=True)      # aucune copie de la session ne reste derrière un échec d'écriture
            raise

    # --- connexion -------------------------------------------------------------------------------------------

    def start_login(self, phone: str | None, pin: str) -> dict:
        """Envoie numéro et PIN (numéro omis : celui de la session enregistrée) ; la confirmation se fait sur le
        téléphone. LoginInvalid si la saisie est mal formée ; TRError si Trade Republic est injoignable."""
        pin = (pin or "").strip()
        with self._guard:
            if phone is None or not phone.strip():
                if self._phone is None:
                    raise LoginInvalid("numéro de téléphone requis")
                phone = self._phone
            else:
                phone = normalize_phone(phone)
            if not PIN_RE.fullmatch(pin):
                raise LoginInvalid("le PIN compte 4 chiffres")
            device_id = self._device_id or str(uuid.uuid4())
            client = AuthClient(self._http, device_id)
            self._pending = None
            try:
                process_id = client.start_login(phone, pin)
            except VersionRejected:
                self._fail(VERSION_MESSAGE)
                return self._state()
            except LoginRejected:
                self._fail(REJECTED_MESSAGE)
                return self._state()
            except TRError as exc:           # injoignable ou en panne : état propre, la route en fait un 502
                self._fail(exc.message)
                raise
            self._pending = _Login(client, process_id, phone, device_id, self._clock())
            self._status, self._message = "pending", None
            log.info("connexion Trade Republic demandée : confirmation attendue sur le téléphone")
            return self._state()

    def poll_login(self) -> dict:
        """Une interrogation de Trade Republic au plus. TRError si Trade Republic est injoignable (processus gardé,
        délais toujours appliqués). Confirmée : renvoie `linked` sans attendre la première actualisation."""
        with self._guard:
            self._expire_pending()
            login = self._pending
            if login is None or self._status != "pending":
                return self._state()
            linked = self._poll(login)
        if linked:
            self._refresh_after_login()
        return self.state()

    def send_code(self, code: str) -> dict:
        """Code d'authentificateur (6 chiffres), puis une interrogation pour obtenir la confirmation."""
        code = (code or "").strip()
        if not CODE_RE.fullmatch(code):
            raise LoginInvalid("le code compte 6 chiffres")
        with self._guard:
            self._expire_pending()
            login = self._pending
            if login is None or self._status != "authenticator_required":
                return self._state()
            try:
                login.client.send_code(login.process_id, code)
            except VersionRejected:
                self._fail(VERSION_MESSAGE)
                return self._state()
            except LoginRejected:
                self._message = CODE_REJECTED_MESSAGE
                return self._state()
            except TRError as exc:           # processus gardé : un nouvel essai reste possible jusqu'à 600 s
                self._message = exc.message
                raise
            linked = self._poll(login)
        if linked:
            self._refresh_after_login()
        return self.state()

    def _poll(self, login: _Login) -> bool:
        """Interroge le processus (sous `_guard`) ; True si la connexion vient d'être confirmée et enregistrée."""
        try:
            status, session = login.client.poll(login.process_id)
        except VersionRejected:
            self._fail(VERSION_MESSAGE)
            return False
        except LoginRejected:
            self._fail(FAILED_MESSAGE)
            return False
        except TRError as exc:               # processus gardé, délais toujours appliqués
            self._message = exc.message
            raise
        if status in ("pending", "authenticator_required"):
            self._status, self._message = status, None
            return False
        if status == "failed":
            self._fail(FAILED_MESSAGE)
            return False
        if session is None or not session.cookies or not securities_accounts(session):
            log.warning("connexion Trade Republic confirmée sans session utilisable")
            self._fail(INCOMPLETE_MESSAGE)
            return False
        self._save(login.phone, login.device_id, session)
        self._session, self._phone, self._device_id = session, login.phone, login.device_id
        self._pending, self._status, self._message = None, "linked", None
        log.info("connexion Trade Republic confirmée")
        return True

    def _refresh_after_login(self) -> None:
        """Portefeuilles créés tout de suite ; première actualisation en arrière-plan (la requête n'attend pas)."""
        with self._guard:
            session = self._session
        if session is None:
            return                           # déconnecté entre-temps
        kinds = securities_accounts(session)
        now = self._clock().isoformat()
        self._write(_committed(lambda conn: ensure_wallets(conn, now, kinds)))
        self._spawn(self._login_refresh)

    def _login_refresh(self) -> None:
        try:
            self.refresh("connexion")
        except (RefreshBusy, NotConfigured):
            pass                             # déjà en cours, ou déconnecté entre-temps
        except Exception as exc:     # noqa: BLE001 — fil d'arrière-plan : journalisé sans détail sensible
            log.error("échec de l'actualisation de connexion Trade Republic (%s)", type(exc).__name__)

    def logout(self) -> None:
        """Oublie la session et le numéro (fichier supprimé) ; les portefeuilles et leur historique restent."""
        with self._guard:
            if self._session_file is not None:
                self._session_file.unlink(missing_ok=True)
            self._session = self._phone = self._device_id = self._pending = None
            self._status, self._message = "unlinked", None
        log.info("session Trade Republic supprimée")

    # --- actualisation ---------------------------------------------------------------------------------------

    def refresh(self, trigger: str) -> RefreshSummary:
        """Renouvelle la session, lit chaque enveloppe et enregistre un relevé (ou l'erreur) par portefeuille."""
        with self._guard:
            session, phone, device_id = self._session, self._phone, self._device_id
        if session is None:
            raise NotConfigured("compte Trade Republic non relié")
        if not self._lock.acquire(blocking=False):
            raise RefreshBusy("une actualisation est déjà en cours")
        try:
            started = time.monotonic()
            readings, error, expired = None, None, False
            try:
                renewed = AuthClient(self._http, device_id).refresh(session)
                with self._guard:
                    if self._session is session:     # ni déconnexion ni nouvelle connexion entre-temps
                        self._session = session = renewed    # en mémoire d'abord : `tr_refresh` a pu changer
                        try:
                            self._save(phone, device_id, renewed)
                        except OSError as exc:
                            log.error("session Trade Republic renouvelée non enregistrée (%s)", type(exc).__name__)
                with Stream.open(self._connector, renewed) as stream:
                    readings = read_all(renewed, stream)
                if not readings:             # aucun compte-titres dans la session : échec, jamais un succès muet
                    readings, error = None, NO_ACCOUNT_MESSAGE
                    log.error("lecture Trade Republic impossible (aucun compte-titres dans la session)")
            except SessionExpired:
                error, expired = EXPIRED_MESSAGE, True
            except VersionRejected:
                error = VERSION_MESSAGE
            except TRError as exc:
                error = exc.message
            except Exception as exc:     # noqa: BLE001 — réponse inattendue : erreur enregistrée, pas de plantage
                error = f"réponse inattendue de Trade Republic ({type(exc).__name__})"
                log.error("lecture Trade Republic impossible (%s)", type(exc).__name__)
            taken_at = self._clock().isoformat()

            def record(conn):
                if readings is not None:
                    missing = {k: i for k, i in wallet_ids(conn).items() if k not in readings}
                    targets = ensure_wallets(conn, taken_at, readings)
                    for kind, wallet_id in targets.items():
                        wallets.record_reading(conn, wallet_id, taken_at, readings[kind])
                    for wallet_id in missing.values():     # enveloppe disparue de la session : jamais figée en silence
                        wallets.record_error(conn, wallet_id, taken_at, MISSING_ACCOUNT_MESSAGE)
                    return RefreshSummary(refreshed=len(targets), errors=len(missing))
                targets = wallet_ids(conn)
                for wallet_id in targets.values():
                    wallets.record_error(conn, wallet_id, taken_at, error)
                return RefreshSummary(refreshed=0, errors=len(targets))
            summary = self._write(_committed(record))
            with self._guard:
                if self._session is session and self._pending is None:
                    self._status = "expired" if expired else "linked"
                    self._message = error
            positions = sum(len(r.positions) for r in (readings or {}).values())
            unpriced = sum(r.unpriced_count for r in (readings or {}).values())
            log.info("actualisation Trade Republic (%s) : %d relevé(s), %d erreur(s), %d position(s) dont %d "
                     "sans cours, %.1f s", trigger, summary.refreshed, summary.errors, positions, unpriced,
                     time.monotonic() - started)
            return summary
        finally:
            self._lock.release()

    def scheduled_tick(self) -> None:
        """Un tour de la synchro planifiée ; n'échoue jamais. Rien n'est tenté sans session, session expirée ou
        connexion en attente (confirmation ou code d'authentificateur)."""
        with self._guard:
            self._expire_pending()
            idle = self._session is None or self._status == "expired" or self._pending is not None
        if idle:
            return
        try:
            self.refresh("planifiée")
        except (RefreshBusy, NotConfigured):
            pass
        except Exception as exc:     # noqa: BLE001 — journalisé sans détail sensible, nouvel essai au tour suivant
            log.error("échec de l'actualisation planifiée de Trade Republic (%s)", type(exc).__name__)
