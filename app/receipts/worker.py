"""Processus d'analyse des tickets, lancé et surveillé par `app.receipts.isolation` :
`python -P -m app.receipts.worker <module>:<classe du lecteur>`.

Un ticket vient d'un e-mail, donc de n'importe qui, et un PDF de 1 Ko peut se décompresser en centaines de Mo.
Ce processus ne reçoit que des chemins de PDF et ne rend que du JSON, une ligne par fichier ; il n'ouvre ni la base ni
le réseau, et n'écrit aucun fichier. Il se termine quand l'application ferme son entrée ou s'arrête.
"""
import json
import os
import signal
import sys
from dataclasses import asdict
from importlib import import_module
from pathlib import Path

from app.receipts.base import ReceiptParser
from app.receipts.model import ReceiptParseError

# Mémoire laissée à l'analyse en plus de ce qu'occupent Python et pdfplumber une fois chargés (environ 50 Mo). Un
# ticket normal en demande une quinzaine ; le total doit tenir dans le conteneur (256 Mo) à côté de l'application.
HEADROOM_BYTES = 80 * 1024 * 1024


def _limit_memory() -> None:
    """Linux seulement : au-delà de la marge, Python lève MemoryError ; et si la mémoire du conteneur manque malgré
    tout, le système arrête ce processus plutôt que l'application."""
    try:
        import resource
        Path("/proc/self/oom_score_adj").write_text("1000")
        used = int(Path("/proc/self/statm").read_text().split()[0]) * resource.getpagesize()
        resource.setrlimit(resource.RLIMIT_AS, (used + HEADROOM_BYTES,) * 2)
    except (ImportError, OSError, ValueError):      # autre système : il reste le délai imposé par l'application
        pass


def _out_of_memory(exc: BaseException | None) -> bool:
    """MemoryError, y compris derrière l'exception dont pdfplumber enveloppe celles de pdfminer."""
    while exc is not None:
        if isinstance(exc, MemoryError):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _read(parser: ReceiptParser, pdf: Path) -> dict:
    """Nature et contenu en un seul échange : `kind` ne lit que le début du ticket, `parse` décide seul du reste."""
    answer: dict = {"kind": None, "parsed": None, "error": None, "memory": False}
    try:
        answer["kind"] = parser.kind(pdf)
        answer["parsed"] = asdict(parser.parse(pdf))
    except ReceiptParseError as exc:
        answer["error"] = str(exc)
    except Exception as exc:        # noqa: BLE001 - PDF quelconque : toute erreur est une réponse
        answer["memory"] = _out_of_memory(exc)
        answer["error"] = f"lecture impossible ({type(exc).__name__})"
    return answer


def main(spec: str) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)        # Ctrl+C : l'application décide de la fin
    # Les réponses passent par une copie de la sortie standard ; un `print` égaré d'une bibliothèque n'y arrive pas.
    out = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="ascii", newline="\n")
    os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    module, name = spec.split(":")
    parser = getattr(import_module(module), name)()
    _limit_memory()
    print(json.dumps({"ready": True}), file=out, flush=True)
    for line in sys.stdin.buffer:
        answer = _read(parser, Path(json.loads(line)["pdf"]))
        print(json.dumps(answer, default=lambda moment: moment.isoformat()), file=out, flush=True)


if __name__ == "__main__":
    main(sys.argv[1])
