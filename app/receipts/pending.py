"""Relecture, au démarrage, des tickets en attente d'un lecteur (une enseigne nouvellement prise en charge)."""
import logging
import threading
from pathlib import Path

from app.receipts.base import ReceiptParser
from app.receipts.matching import match_receipts
from app.receipts.service import InTransaction, reread_each

log = logging.getLogger(__name__)


class PendingReader(threading.Thread):
    """En tâche de fond, une fois le serveur à l'écoute : un PDF hostile ou très lent ne retarde ni n'empêche plus le
    démarrage. Les tickets lus sont ensuite rapprochés des débits."""

    def __init__(self, in_transaction: InTransaction, receipts_dir: Path, parsers: list[ReceiptParser]):
        super().__init__(daemon=True, name="tickets-en-attente")
        self._in_transaction, self._dir, self._parsers = in_transaction, receipts_dir, parsers
        self._stopping = threading.Event()

    def run(self) -> None:
        try:
            if reread_each(self._in_transaction, self._dir, self._parsers, only_pending=True,
                           should_stop=self._stopping.is_set):
                self._in_transaction(match_receipts)
        except Exception as exc:        # noqa: BLE001 - les tickets restants seront relus au prochain démarrage
            log.warning("relecture des tickets en attente interrompue : %s", type(exc).__name__)

    def stop(self, timeout: float) -> None:
        """Termine le ticket en cours, sans commencer le suivant."""
        self._stopping.set()
        if threading.current_thread() is not self:
            self.join(timeout)
