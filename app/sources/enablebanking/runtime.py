"""Enable Banking dans l'application : client, connexion, synchro manuelle ou planifiée, une seule à la fois.

`read` ouvre une connexion sans verrou (récupération réseau), `write` passe par le verrou d'écriture de l'appli.
"""
import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone

from app.config import BankSettings
from app.importer.service import OnNewTransactions
from app.sources.enablebanking.client import (Client, EnableBankingError, SessionExpired, Transport,
                                              urllib_transport)
from app.sources.enablebanking.link import (Runner, SyncSummary, check_country, complete_connection, consume_state,
                                            list_aspsps, mark_closure, revoke, start_connection, sync,
                                            unclosed_sessions)

log = logging.getLogger(__name__)

FINISH_WAIT_S = 120      # attente maximale d'une synchro en cours au retour de la banque
ASPSP_CACHE_S = 3600     # la liste des banques d'Enable Banking change rarement


class NotConfigured(RuntimeError):
    pass


class SyncBusy(RuntimeError):
    pass


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _committed(fn):
    def run(conn):
        result = fn(conn)
        conn.commit()
        return result
    return run


def _already_closed(exc: EnableBankingError) -> bool:
    """La demande de fermeture est arrivée : réponse 2xx illisible, ou refus d'une session qui n'existe plus. Une panne
    du réseau, une limite (429), une erreur 5xx ou un refus de la clé (401, 403 sans rapport avec la session) laissent
    au contraire l'accès ouvert."""
    return (isinstance(exc, SessionExpired) or 200 <= exc.status < 300
            or (400 <= exc.status < 500 and exc.status not in (401, 403, 429)))


class BankRuntime:
    def __init__(self, bank: BankSettings | None, read: Runner, write: Runner, on_new: OnNewTransactions,
                 transport: Transport = urllib_transport, clock: Callable[[], datetime] = _utc_now):
        self.bank, self._read, self._write, self._on_new, self._clock = bank, read, write, on_new, clock
        self.client: Client | None = None
        if bank is not None:
            try:
                self.client = Client(bank.app_id, bank.key_pem, transport=transport,
                                     clock=lambda: clock().timestamp())
            except (ValueError, TypeError) as exc:
                log.warning("Enable Banking désactivé : clé privée invalide (%s)", type(exc).__name__)
        self._sync_lock = threading.Lock()
        self._aspsps: dict[str, tuple[float, list[dict]]] = {}     # pays -> (instant, banques)

    def write(self, fn):
        """Écriture sous le verrou de l'application."""
        return self._write(fn)

    @property
    def configured(self) -> bool:
        return self.client is not None

    def _client(self) -> Client:
        if self.client is None:
            raise NotConfigured("récupération bancaire non configurée")
        return self.client

    def aspsps(self, country: str) -> list[dict]:
        """Banques d'Enable Banking pour un pays (mises en cache une heure)."""
        country = check_country(country)
        client = self._client()
        cached = self._aspsps.get(country)
        if cached is not None and time.monotonic() - cached[0] < ASPSP_CACHE_S:
            return cached[1]
        found = list_aspsps(client, country)
        self._aspsps[country] = (time.monotonic(), found)
        return found

    def start(self, aspsp_name: str | None = None, country: str | None = None) -> str:
        """Autorisation auprès d'une banque : celle demandée, sinon celle de la configuration (EB_ASPSP)."""
        client = self._client()
        return start_connection(self._write, client, self.bank, self._clock(), aspsp_name, country)

    def finish(self, code: str, state: str) -> SyncSummary:
        """Retour de la banque : `state` vérifié et consommé, session ouverte, comptes rattachés, première synchro
        (l'historique long n'est souvent disponible que dans l'heure qui suit l'autorisation)."""
        client = self._client()
        self._write(_committed(lambda conn: consume_state(conn, state, self._clock())))
        session = client.create_session(code)
        try:
            connected = self._write(_committed(lambda conn: complete_connection(conn, client, session, self._clock())))
        except Exception:
            self._abandon(session)
            raise
        self._close_sessions(connected.replaced_sessions)
        # la connexion est établie : attendre une synchro planifiée en cours plutôt que d'échouer
        return self.sync("connexion", wait_s=FINISH_WAIT_S)

    def _abandon(self, session: dict) -> None:
        """Ferme une session qui n'a pas pu être enregistrée : faute de trace en base, rien ne la fermerait plus."""
        session_id = session.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            return
        try:
            self._client().delete_session(session_id)
        except Exception as exc:     # noqa: BLE001 — l'erreur d'enregistrement prime
            log.warning("session bancaire non enregistrée et non fermée (%s)", type(exc).__name__)

    def reject(self, state: str) -> None:
        """Retour en erreur : le `state` est consommé (vérifié) sans ouvrir de session."""
        self._write(_committed(lambda conn: consume_state(conn, state, self._clock())))

    def sync(self, trigger: str, wait_s: float = 0, link_id: int | None = None) -> SyncSummary:
        client = self._client()
        acquired = self._sync_lock.acquire(timeout=wait_s) if wait_s > 0 else self._sync_lock.acquire(blocking=False)
        if not acquired:
            raise SyncBusy("une synchronisation est déjà en cours")
        try:
            return sync(self._read, self._write, client, trigger, self._on_new, self._clock, link_id)
        finally:
            self._sync_lock.release()

    def disconnect(self, link_id: int | None = None) -> int:
        """Déconnecte une banque (`link_id`) ou toutes ; renvoie le nombre d'accès dont la fermeture n'a pas été
        confirmée par Enable Banking (ils restent ouverts jusqu'à leur échéance, faute de nouvel essai)."""
        return self._close_sessions(self._write(_committed(lambda conn: revoke(conn, link_id))))

    def _close_sessions(self, sessions: list[str]) -> int:
        """Ferme des sessions côté Enable Banking, chacune indépendamment. Une fermeture non confirmée est retentée
        à chaque synchro planifiée jusqu'à l'échéance du consentement."""
        unclosed = 0
        for session_id in sessions:
            closed = True
            try:
                self._client().delete_session(session_id)
            except EnableBankingError as exc:
                closed = _already_closed(exc)
                log.info("fermeture d'une session bancaire : %s (%s)", "déjà close" if closed else "à refaire",
                         exc.code)
            except Exception as exc:     # noqa: BLE001 — la session suivante doit être fermée elle aussi
                closed = False
                log.warning("fermeture d'une session bancaire : à refaire (%s)", type(exc).__name__)
            self._write(_committed(lambda conn, i=session_id, c=closed: mark_closure(conn, i, c)))
            unclosed += not closed
        return unclosed

    def _retry_closures(self) -> None:
        self._close_sessions(self._read(lambda conn: unclosed_sessions(conn, self._clock())))

    def scheduled_tick(self) -> None:
        """Un tour de la synchro planifiée ; n'échoue jamais (le thread continue)."""
        if not self.configured:
            return
        try:
            self._retry_closures()
        except Exception as exc:     # noqa: BLE001 — la synchro n'en dépend pas
            log.error("échec de la fermeture d'anciennes sessions bancaires (%s)", type(exc).__name__)
        try:
            self.sync("planifiée")
        except SyncBusy:
            pass
        except Exception as exc:     # noqa: BLE001 — journalisé sans détail sensible, nouvel essai au tour suivant
            log.error("échec de la synchro bancaire planifiée (%s)", type(exc).__name__)
