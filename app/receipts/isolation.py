"""Lecture des tickets dans un processus à part, borné en mémoire et en temps (voir `app.receipts.worker`).

`IsolatedParser(SuperUParser())` s'utilise comme le lecteur qu'il enveloppe. Le processus sert tous les tickets d'un
passage, car charger pdfplumber prend plusieurs secondes sur un Raspberry Pi, puis s'arrête après quelques secondes
d'inactivité pour rendre sa mémoire.
"""
import hashlib
import json
import logging
import os
import queue
import subprocess
import sys
import threading
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from app.receipts.base import ReceiptParser
from app.receipts.model import ParsedReceipt, ParserUnavailable, Payment, ReceiptLine, ReceiptParseError

log = logging.getLogger(__name__)

START_TIMEOUT_S = 60        # chargement de pdfplumber, sans code compilé en cache, sur un Raspberry Pi occupé
READ_TIMEOUT_S = 60         # un ticket normal se lit en une seconde ou deux
IDLE_S = 30
MAX_ANSWER = 1024 * 1024    # un ticket de cent articles en fait 15 Ko
TOO_HEAVY = "PDF trop lourd à analyser"
TOO_LONG = "PDF trop long à analyser"

_COMMAND = [sys.executable, "-P", "-m", "app.receipts.worker"]


def _environment() -> dict[str, str]:
    """Les mêmes modules que l'application, et rien d'autre : ni mot de passe ni clé, inutiles pour lire un PDF."""
    env = {"PYTHONPATH": os.pathsep.join(path or os.getcwd() for path in sys.path), "PYTHONDONTWRITEBYTECODE": "1"}
    # Windows : sans la première, Python ne démarre pas ; sans la seconde, le système crée un dossier nommé
    # « %SystemDrive% » dans le dossier courant.
    env |= {name: os.environ[name] for name in ("SYSTEMROOT", "SYSTEMDRIVE") if name in os.environ}
    return env


class _Worker:
    """Un processus d'analyse prêt à répondre. `served` : nombre de PDF déjà confiés."""

    def __init__(self, spec: str):
        self.served = 0
        try:
            self._proc = subprocess.Popen([*_COMMAND, spec], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=subprocess.DEVNULL, env=_environment(),
                                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            raise ParserUnavailable(f"analyse des tickets impossible à lancer ({type(exc).__name__})") from None
        # Un fil lit les réponses : attendre un tube avec un délai n'existe pas sous Windows.
        self._answers: queue.SimpleQueue[bytes] = queue.SimpleQueue()
        threading.Thread(target=self._pump, daemon=True, name="tickets-reponses").start()
        try:
            ready = self._receive(START_TIMEOUT_S)
        except TimeoutError:
            ready = None
        if ready is None:
            self.kill()
            raise ParserUnavailable("analyse des tickets impossible à lancer")

    def _pump(self) -> None:
        try:
            with self._proc.stdout as stream:
                while line := stream.readline(MAX_ANSWER + 1):
                    self._answers.put(line)
        finally:
            self._answers.put(b"")          # processus terminé

    def _receive(self, timeout: float) -> dict | None:
        """Prochaine réponse, ou None si le processus s'est arrêté ou répond sans fin ; TimeoutError au-delà."""
        try:
            line = self._answers.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError from None
        return json.loads(line) if line.endswith(b"\n") else None

    def ask(self, pdf: Path, timeout: float) -> dict | None:
        self.served += 1
        try:
            self._proc.stdin.write(json.dumps({"pdf": str(pdf.absolute())}).encode() + b"\n")
            self._proc.stdin.flush()
        except OSError:                     # processus arrêté depuis la dernière réponse
            return None
        return self._receive(timeout)

    def kill(self) -> None:
        self._proc.kill()
        with suppress(subprocess.TimeoutExpired):
            self._proc.wait(10)
        with suppress(OSError):
            self._proc.stdin.close()


class IsolatedParser:
    """Lecteur de tickets exécuté dans un processus à part. Un PDF qui le tue, l'endort ou l'étouffe donne une
    ReceiptParseError ; un processus impossible à lancer, ParserUnavailable (le ticket n'y est pour rien)."""

    def __init__(self, parser: ReceiptParser, timeout_s: float = READ_TIMEOUT_S):
        self.store = parser.store
        self._spec = f"{type(parser).__module__}:{type(parser).__qualname__}"
        self._timeout_s = timeout_s
        self._lock = threading.Lock()       # un PDF à la fois
        self._worker: _Worker | None = None
        self._last: tuple[str, dict] | None = None      # réponse donnée à `kind`, pour le `parse` qui suit
        self._idle: threading.Timer | None = None

    def kind(self, pdf: Path) -> str | None:
        """Lève ReceiptParseError si l'analyse a dû être abandonnée."""
        answer = self._answer(pdf, keep=True)
        if answer.get("abandoned"):
            raise ReceiptParseError(answer["error"])
        return answer["kind"]

    def parse(self, pdf: Path) -> ParsedReceipt:
        answer = self._answer(pdf, keep=False)
        data = answer.get("parsed")
        if data is None:
            raise ReceiptParseError(answer["error"])
        return ParsedReceipt(data["shop"], datetime.fromisoformat(data["purchased_at"]), data["total_cents"],
                             [ReceiptLine(**line) for line in data["lines"]],
                             [Payment(**payment) for payment in data["payments"]])

    def close(self) -> None:
        with self._lock:
            self._stop()

    def _answer(self, pdf: Path, keep: bool) -> dict:
        with open(pdf, "rb") as handle:     # l'empreinte, pas le chemin : `kind` lit une copie temporaire du ticket
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        with self._lock:
            answer = self._last[1] if self._last and self._last[0] == digest else self._exchange(pdf)
            # un abandon n'est pas gardé : il peut tenir à une machine surchargée, un nouvel essai doit en être un
            self._last = (digest, answer) if keep and not answer.get("abandoned") else None
            return answer

    def _exchange(self, pdf: Path) -> dict:
        if self._idle is not None:
            self._idle.cancel()
        while True:
            if self._worker is None:
                self._worker = _Worker(self._spec)
            fresh = self._worker.served == 0
            try:
                answer = self._worker.ask(pdf, self._timeout_s)
            except TimeoutError:
                return self._abandon(TOO_LONG)
            if answer is not None and not answer["memory"]:
                self._leave_when_idle(self._worker)
                return answer
            if fresh:
                return self._abandon(TOO_HEAVY)
            self._stop()        # peut-être usé par les PDF précédents : un second essai dans un processus neuf

    def _abandon(self, message: str) -> dict:
        self._stop()
        log.warning("analyse d'un ticket abandonnée : %s", message)
        return {"kind": None, "error": message, "abandoned": True}

    def _stop(self) -> None:
        if self._worker is not None:
            self._worker.kill()
            self._worker = None

    def _leave_when_idle(self, worker: _Worker) -> None:
        served = worker.served

        def leave() -> None:
            with self._lock:
                if self._worker is worker and worker.served == served:
                    self._stop()
        self._idle = threading.Timer(IDLE_S, leave)
        self._idle.daemon = True
        self._idle.start()
