"""Client Trade Republic (API privée non officielle, lecture seule) : authentification HTTP « web v2 » puis flux
WebSocket. Les transports HTTP et WebSocket sont injectables : les tests n'appellent jamais le réseau.

Le client n'envoie que l'authentification, `connect`, `sub` et `unsub`. Aucun message d'erreur ne contient le PIN, le
numéro de téléphone, un cookie ni le contenu d'une réponse ou d'une trame.
"""
import base64
import binascii
import http.client
import json
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Callable, Literal, Protocol

# Constantes susceptibles de changer côté Trade Republic (à ajuster ici, nulle part ailleurs).
BASE_URL = "https://api.traderepublic.com"
WS_URL = "wss://api.traderepublic.com"
ORIGIN = "https://app.traderepublic.com"
APP_VERSION = "13.40.5"
PLATFORM = "webtrading"
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
WS_PROTOCOL_VERSION = 31
CONNECT_PAYLOAD = {"locale": "fr", "platformId": "webtrading", "platformVersion": "chrome - 130.0.0",
                   "clientId": "app.traderepublic.com", "clientVersion": "5582"}
PREFERRED_VENUE = "LSX"

LOGIN_TIMEOUT_S = 120      # attente de la confirmation de connexion sur le téléphone (au total)
WAIT_CAP_S = 30            # attente de chaque réponse WebSocket
HTTP_TIMEOUT_S = 30
SESSION_COOKIE = "tr_session"

# Statuts d'un processus de connexion (valeurs en majuscules) vers l'état exposé ; à ajuster après essai réel.
PROCESS_STATUS = {"CONFIRMED": "confirmed", "COMPLETED": "confirmed",
                  "AUTHENTICATOR_REQUIRED": "authenticator_required",
                  "PENDING": "pending", "CREATED": "pending", "IN_PROGRESS": "pending",
                  "FAILED": "failed", "EXPIRED": "failed", "REJECTED": "failed", "CANCELED": "failed"}

HttpResponse = tuple[int, list[tuple[str, str]], bytes]
HttpTransport = Callable[[str, str, dict[str, str], bytes | None], HttpResponse]
LoginStatus = Literal["pending", "authenticator_required", "confirmed", "failed"]


class TRError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class LoginRejected(TRError):
    """Numéro, PIN ou code refusé par Trade Republic."""


class SessionExpired(TRError):
    """Session refusée au renouvellement : se reconnecter sur le téléphone."""


class VersionRejected(TRError):
    """Version d'application refusée : `APP_VERSION` est à mettre à jour."""


def urllib_http(method: str, url: str, headers: dict[str, str], body: bytes | None) -> HttpResponse:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_S) as response:   # certificat vérifié par défaut
            return response.status, list(response.headers.items()), response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, list(exc.headers.items()), exc.read()
    except (urllib.error.URLError, http.client.HTTPException, OSError):
        raise TRError(0, "NETWORK", "Trade Republic injoignable") from None


def _json(raw: bytes) -> dict:
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _error_code(data: dict) -> str:
    """Premier code d'erreur d'un corps JSON (`errors[0].errorCode`, `error` ou `code`), « » s'il n'y en a pas."""
    errors = data.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict) and isinstance(errors[0].get("errorCode"), str):
        return errors[0]["errorCode"]
    for key in ("error", "code", "errorCode"):
        if isinstance(data.get(key), str):
            return data[key]
    return ""


def _cookies_from(headers: list[tuple[str, str]]) -> dict[str, str]:
    """name=value de chaque en-tête Set-Cookie (attributs Path, Max-Age, Expires… ignorés)."""
    found = {}
    for name, value in headers:
        if name.lower() == "set-cookie":
            pair = value.split(";", 1)[0]
            key, sep, val = pair.partition("=")
            if sep and key.strip():
                found[key.strip()] = val.strip()
    return found


def _cookie_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookies.items())


@dataclass
class Session:
    cookies: dict[str, str]

    def to_json(self) -> dict:
        return {"cookies": dict(self.cookies)}

    @classmethod
    def from_json(cls, data: object) -> "Session":
        cookies = data.get("cookies") if isinstance(data, dict) else None
        if not isinstance(cookies, dict):
            return cls({})
        return cls({k: v for k, v in cookies.items() if isinstance(k, str) and isinstance(v, str)})

    def claims(self) -> dict:
        """Charge utile du JWT du cookie de session, décodée sans vérification de signature ; {} si absente."""
        parts = self.cookies.get(SESSION_COOKIE, "").split(".")
        if len(parts) != 3:
            return {}
        try:
            data = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
        except (binascii.Error, ValueError):
            return {}
        return data if isinstance(data, dict) else {}


class AuthClient:
    def __init__(self, http: HttpTransport = urllib_http, device_id: str | None = None):
        self._http = http
        self._device = base64.b64encode(
            json.dumps({"stableDeviceId": device_id or str(uuid.uuid4())}).encode()).decode("ascii")
        self._cookies: dict[str, str] = {}       # cookies du processus de connexion en cours

    def _headers(self, cookies: dict[str, str], body: bool) -> dict[str, str]:
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT, "X-TR-Platform": PLATFORM,
                   "X-TR-App-Version": APP_VERSION, "X-TR-Device-Info": self._device}
        if body:
            headers["Content-Type"] = "application/json"
        if cookies:
            headers["Cookie"] = _cookie_header(cookies)
        return headers

    def _call(self, method: str, path: str, body: dict | None, cookies: dict[str, str],
              rejected: tuple[int, ...], rejected_type: type[TRError]) -> tuple[dict, dict[str, str]]:
        """Appelle `path` ; renvoie (corps JSON, cookies reçus). Message d'erreur sans contenu de réponse."""
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        status, headers, raw = self._http(method, BASE_URL + path, self._headers(cookies, body is not None), payload)
        data = _json(raw)
        if not 200 <= status < 300:
            code = _error_code(data) or str(status)
            if "VERSION" in code.upper():
                raise VersionRejected(status, code, "version d'application refusée par Trade Republic")
            if status in rejected:
                raise rejected_type(status, code, "connexion refusée par Trade Republic")
            raise TRError(status, code, f"erreur Trade Republic (HTTP {status})")
        return data, _cookies_from(headers)

    def start_login(self, phone: str, pin: str) -> str:
        self._cookies = {}
        data, cookies = self._call("POST", "/api/v2/auth/web/login", {"phoneNumber": phone, "pin": pin}, {},
                                   (400, 401, 403), LoginRejected)
        self._cookies.update(cookies)
        process_id = data.get("processId")
        if not isinstance(process_id, str) or not process_id:
            raise TRError(200, "INVALID_JSON", "réponse inattendue de Trade Republic")
        return process_id

    def poll(self, process_id: str) -> tuple[LoginStatus, Session | None]:
        data, cookies = self._call("GET", f"/api/v2/auth/web/login/processes/{process_id}", None, self._cookies,
                                   (401, 403), LoginRejected)
        self._cookies.update(cookies)
        flow = " ".join(str(data.get(k, "")) for k in ("flow", "type", "nextStep")).lower()
        status = PROCESS_STATUS.get(str(data.get("status", "")).upper(), "pending")
        if status == "pending" and "authenticator" in flow:
            status = "authenticator_required"
        if status == "confirmed":
            return "confirmed", Session(dict(self._cookies))
        return status, None

    def send_code(self, process_id: str, code: str) -> None:
        _, cookies = self._call("POST", f"/api/v2/auth/web/login/processes/{process_id}/authenticator-verification",
                                {"code": code}, self._cookies, (400, 401, 403), LoginRejected)
        self._cookies.update(cookies)

    def refresh(self, session: Session) -> Session:
        _, cookies = self._call("GET", "/api/v1/auth/web/session", None, session.cookies, (401, 403), SessionExpired)
        return Session({**session.cookies, **cookies})


class WsConnection(Protocol):
    def send(self, text: str) -> None: ...
    def recv(self, timeout: float) -> str: ...
    def close(self) -> None: ...


WsConnector = Callable[[str, dict[str, str]], WsConnection]


class _WebsocketsConnection:
    """Adapte `websockets.sync` au Protocol : erreurs de connexion en TRError, délai dépassé en TimeoutError."""

    def __init__(self, ws):
        self._ws = ws

    def send(self, text: str) -> None:
        from websockets.exceptions import WebSocketException
        try:
            self._ws.send(text)
        except (WebSocketException, OSError):
            raise TRError(0, "NETWORK", "Trade Republic injoignable") from None

    def recv(self, timeout: float) -> str:
        from websockets.exceptions import WebSocketException
        try:
            message = self._ws.recv(timeout=timeout)
        except TimeoutError:    # sous-classe d'OSError : à laisser remonter pour que Stream en fasse un TIMEOUT
            raise
        except (WebSocketException, OSError):
            raise TRError(0, "NETWORK", "Trade Republic injoignable") from None
        return message if isinstance(message, str) else message.decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:    # noqa: BLE001 - fermeture au mieux, rien à signaler
            pass


def websockets_connector(url: str, headers: dict[str, str]) -> WsConnection:
    from websockets.exceptions import WebSocketException
    from websockets.sync.client import connect
    try:
        return _WebsocketsConnection(connect(url, additional_headers=headers, open_timeout=WAIT_CAP_S))
    except (WebSocketException, OSError, TimeoutError):
        raise TRError(0, "NETWORK", "Trade Republic injoignable") from None


class Stream:
    """Flux WebSocket : un abonnement à la fois, ouvert puis fermé par `request`."""

    def __init__(self, ws: WsConnection):
        self._ws, self._next = ws, 1

    @classmethod
    def open(cls, connector: WsConnector, session: Session) -> "Stream":
        headers = {"User-Agent": USER_AGENT, "Origin": ORIGIN}
        if session.cookies:
            headers["Cookie"] = _cookie_header(session.cookies)
        stream = cls(connector(WS_URL, headers))
        try:
            stream._ws.send(f"connect {WS_PROTOCOL_VERSION} {json.dumps(CONNECT_PAYLOAD)}")
            if stream._receive(WAIT_CAP_S) != "connected":
                raise TRError(0, "PROTOCOL", "connexion Trade Republic refusée")
        except BaseException:
            stream.close()
            raise
        return stream

    def _receive(self, timeout: float) -> str:
        try:
            return self._ws.recv(timeout)
        except TimeoutError:
            raise TRError(0, "TIMEOUT", "Trade Republic ne répond pas") from None

    def request(self, payload: dict, timeout: float = WAIT_CAP_S) -> dict | list:
        """Abonne, renvoie la première réponse (`<n> A <json>`, objet ou tableau JSON) puis se désabonne. Les autres identifiants et les
        deltas (`D`) sont ignorés ; une trame `E` lève TRError sans en reprendre le contenu."""
        sub_id, self._next = self._next, self._next + 1
        self._ws.send(f"sub {sub_id} {json.dumps(payload)}")
        deadline = time.monotonic() + timeout
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TRError(0, "TIMEOUT", "Trade Republic ne répond pas")
                frame = self._receive(remaining)
                head, _, rest = frame.partition(" ")
                if head != str(sub_id):
                    continue
                kind, _, body = rest.partition(" ")
                if kind == "E":
                    raise TRError(0, _error_code(_json(body.encode("utf-8"))) or "ERROR", "erreur renvoyée par Trade Republic")
                if kind == "A":
                    try:
                        data = json.loads(body)
                    except ValueError:
                        data = None
                    if not isinstance(data, (dict, list)):
                        raise TRError(0, "INVALID_JSON", "réponse inattendue de Trade Republic")
                    return data
        finally:
            try:
                self._ws.send(f"unsub {sub_id}")
            except TRError:
                pass

    def close(self) -> None:
        self._ws.close()

    def __enter__(self) -> "Stream":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
