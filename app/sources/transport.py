"""Transport HTTP commun aux sources : réponse bornée en taille et en durée, aucune redirection suivie.

Aucun message d'erreur ne contient l'adresse appelée (celle de Helius porte la clé), un en-tête ni un corps.
"""
import http.client
import time
import urllib.error
import urllib.request
from functools import lru_cache

TIMEOUT_S = 30                    # attente d'une connexion ou d'une lecture
# Lecture du corps entier : TIMEOUT_S ne vaut que pour une lecture, un octet de temps en temps bloquerait la source
# jusqu'au redémarrage. Durée vérifiée entre deux lectures, donc dépassée de TIMEOUT_S au plus.
DEADLINE_S = 120
MAX_BYTES = 8 * 1024 * 1024       # analysé, un JSON occupe une dizaine de fois sa taille (conteneur de 256 Mo)
MAX_ERROR_BYTES = 64 * 1024
_BLOCK = 64 * 1024

Response = tuple[int, list[tuple[str, str]], bytes]      # (statut, en-têtes, corps)


class TransportError(Exception):
    """Service injoignable, ou réponse abandonnée (trop longue, trop lente, tronquée)."""


class ResponseTooLarge(TransportError):
    """Réponse de plus de MAX_BYTES : la même demande échouera toujours, une demande plus petite peut réussir."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib renverrait les en-têtes secrets (jeton, signature, cookies) à l'hôte cible, même en clair. Aucun des
    services appelés n'a besoin de redirection : la réponse 3xx est rendue telle quelle."""

    def redirect_request(self, *args, **kwargs):
        return None


@lru_cache(maxsize=1)
def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_NoRedirect)      # certificat vérifié par défaut


def _read(response, limit: int, deadline_s: float) -> bytes:
    blocks, size, deadline = [], 0, time.monotonic() + deadline_s
    while block := response.read1(_BLOCK):
        blocks.append(block)
        size += len(block)
        if size > limit:
            raise ResponseTooLarge("réponse trop volumineuse")
        if time.monotonic() > deadline:
            raise TransportError("réponse trop lente")
    if response.length:          # octets annoncés mais non reçus : read1, contrairement à read, ne le signale pas
        raise TransportError("réponse tronquée")
    return b"".join(blocks)


def fetch(method: str, url: str, headers: dict[str, str], body: bytes | None,
          deadline_s: float | None = None) -> Response:
    """Appelle `url` ; TransportError si le service est injoignable ou sa réponse inutilisable.

    Le corps illisible d'une erreur HTTP devient vide : son statut (401, 429, 502…) porte l'information utile."""
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    deadline_s = DEADLINE_S if deadline_s is None else deadline_s
    try:
        with _opener().open(request, timeout=TIMEOUT_S) as response:
            return response.status, list(response.headers.items()), _read(response, MAX_BYTES, deadline_s)
    except urllib.error.HTTPError as exc:
        with exc:
            try:
                raw = _read(exc.fp, MAX_ERROR_BYTES, deadline_s)
            except (TransportError, http.client.HTTPException, OSError):
                raw = b""
            return exc.code, list(exc.headers.items()), raw
    except (http.client.HTTPException, OSError, ValueError) as exc:      # ValueError : redirection mal formée
        raise TransportError(type(exc).__name__) from None


def http_error(status: int) -> str:
    """Message d'une réponse en erreur dont le corps n'explique rien."""
    if 300 <= status < 400:
        return f"redirection inattendue, non suivie (HTTP {status})"
    return f"erreur HTTP {status}"
