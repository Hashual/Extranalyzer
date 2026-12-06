"""Faux Trade Republic pour les tests : transport HTTP et WebSocket scriptables, sans réseau, données fictives.

HTTP : chaque route (méthode + fin de chemin) a une file de réponses ; la dernière est rejouée indéfiniment.
WebSocket : `FakeWs` délivre des trames préparées ; un gestionnaire optionnel réagit à chaque trame envoyée.
"""
import base64
import json
from collections import deque
from typing import Callable

PHONE = "+33600000000"
PIN = "1234"
PROCESS_ID = "proc-fictif-0001"


def make_jwt(claims: dict) -> str:
    """JWT fictif (en-tête.charge utile.signature) : la charge utile est en base64url sans remplissage."""
    def part(data: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")
    return f"{part({'alg': 'none'})}.{part(claims)}.signature"


class FakeTR:
    """Transport HTTP : `FakeTR().on("POST", "/api/v2/auth/web/login", (200, {...}))`.
    Réponse = (statut, corps[, liste de valeurs Set-Cookie])."""

    def __init__(self):
        self.routes: dict[tuple[str, str], list[tuple]] = {}
        self.requests: list[dict] = []

    def on(self, method: str, suffix: str, *responses):
        self.routes[(method, suffix)] = list(responses)
        return self

    def __call__(self, method, url, headers, body):
        self.requests.append({"method": method, "url": url, "headers": headers,
                              "json": json.loads(body) if body else None})
        for (route_method, suffix), queue in self.routes.items():
            if route_method == method and url.endswith(suffix):
                response = queue.pop(0) if len(queue) > 1 else queue[0]
                status, content = response[0], response[1]
                set_cookies = [("Set-Cookie", c) for c in (response[2] if len(response) > 2 else [])]
                raw = content if isinstance(content, bytes) else json.dumps(content).encode()
                return status, [("Content-Type", "application/json"), *set_cookies], raw
        return 404, [], b"{}"


class FakeWs:
    """Connexion WebSocket factice. `frames` : trames à délivrer d'emblée ; `on_send(texte)` renvoie des trames à
    ajouter à la file en réaction à chaque envoi. File vide : `recv` lève TimeoutError, comme la vraie."""

    def __init__(self, frames: list[str] | None = None, on_send: Callable[[str], list[str]] | None = None):
        self.queue = deque(frames or [])
        self.on_send = on_send
        self.sent: list[str] = []
        self.closed = False

    def send(self, text: str) -> None:
        self.sent.append(text)
        if self.on_send:
            self.queue.extend(self.on_send(text))

    def recv(self, timeout: float) -> str:
        if not self.queue:
            raise TimeoutError
        return self.queue.popleft()

    def close(self) -> None:
        self.closed = True


class FakeConnector:
    """WsConnector qui renvoie toujours la même connexion factice et mémorise l'URL et les en-têtes reçus."""

    def __init__(self, ws: FakeWs):
        self.ws, self.calls = ws, []

    def __call__(self, url: str, headers: dict[str, str]) -> FakeWs:
        self.calls.append((url, headers))
        return self.ws
