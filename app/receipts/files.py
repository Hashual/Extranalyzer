"""Écriture durable des fichiers conservés."""
import os
from contextlib import suppress
from pathlib import Path


def write_durable(path: Path, data: bytes) -> None:
    """Écrit `data` dans `path` de façon qu'une coupure de courant laisse l'ancien fichier ou le nouveau, entier.

    À appeler avant de valider la transaction qui cite le fichier : SQLite synchronise ses propres écritures, pas
    les nôtres ; sans fsync, la base pourrait survivre à une coupure avec un ticket dont le PDF est vide.
    """
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "wb") as handle:         # un .tmp resté d'un arrêt brutal est simplement remplacé
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    if os.name == "posix":                      # Windows ne sait pas ouvrir un dossier
        folder = os.open(path.parent, os.O_RDONLY)
        try:
            with suppress(OSError):             # le renommage lui-même ; certains partages réseau le refusent
                os.fsync(folder)
        finally:
            os.close(folder)
