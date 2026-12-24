"""Sources externes face à un service défaillant ou hostile : transports HTTP réels (serveurs locaux), valeurs que
SQLite ne peut pas enregistrer, NFT de spam (données fictives)."""
import json
import threading
import time
from decimal import ROUND_HALF_UP, Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.sources import transport
from app.sources.base import storable, value_cents
from app.sources.enablebanking import client as eb
from app.sources.kraken.client import KrakenClient, KrakenError
from app.sources.solana.client import HeliusClient, HeliusError
from app.sources.traderepublic import client as tr
from tests.fakekraken import API_KEY, API_SECRET

SECRETS = {"Authorization": "Bearer JETON-FICTIF", "API-Key": "CLE-FICTIVE", "API-Sign": "SIGNATURE-FICTIVE",
           "Cookie": "tr_session=FICTIF; tr_refresh=FICTIF"}


@pytest.fixture
def serve():
    """Démarre des serveurs HTTP locaux ; `serve(reponse)` renvoie (port, requêtes reçues)."""
    servers = []

    def start(answer):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append(dict(self.headers))
                try:
                    answer(self)
                except OSError:
                    pass                  # le client est parti sans attendre la fin : c'est ce qu'on vérifie

            def log_message(self, *args):
                pass
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server.server_address[1], received
    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def _enablebanking(url):
    return eb.urllib_transport("GET", url, dict(SECRETS), None)


def _traderepublic(url):
    status, _, raw = tr.urllib_http("GET", url, dict(SECRETS), None)
    return status, raw


TRANSPORTS = pytest.mark.parametrize("call, error", [(_enablebanking, eb.EnableBankingError),
                                                     (_traderepublic, tr.TRError)], ids=["commun", "traderepublic"])


def _send(handler, status, body, announced=None, **headers):
    handler.send_response(status)
    for name, value in headers.items():
        handler.send_header(name, value)
    handler.send_header("Content-Length", str(len(body) if announced is None else announced))
    handler.end_headers()
    handler.wfile.write(body)


@TRANSPORTS
def test_ordinary_answers(serve, call, error):
    port, _ = serve(lambda h: _send(h, 200, b'{"ok": 1}'))
    assert call(f"http://127.0.0.1:{port}/") == (200, b'{"ok": 1}')
    port, _ = serve(lambda h: _send(h, 401, b'{"error": "INVALID"}'))
    assert call(f"http://127.0.0.1:{port}/") == (401, b'{"error": "INVALID"}')
    port, _ = serve(lambda h: _send(h, 200, b""))
    assert call(f"http://127.0.0.1:{port}/") == (200, b"")


@TRANSPORTS
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_is_never_followed(serve, call, error, status):
    """urllib renverrait les en-têtes secrets à l'autre hôte, même en clair."""
    other, stolen = serve(lambda h: _send(h, 200, b"{}"))
    port, received = serve(lambda h: _send(h, status, b"", Location=f"http://localhost:{other}/vol"))
    assert call(f"http://127.0.0.1:{port}/")[0] == status
    assert stolen == [] and received[0]["Authorization"] == SECRETS["Authorization"]


@TRANSPORTS
def test_malformed_redirect_is_a_network_error(serve, call, error):
    port, _ = serve(lambda h: _send(h, 302, b"", Location="http://[mal-forme"))
    with pytest.raises(error) as exc:
        call(f"http://127.0.0.1:{port}/")
    assert (exc.value.status, exc.value.code) == (0, "NETWORK")


@TRANSPORTS
def test_dripping_answer_is_abandoned(serve, call, error, monkeypatch):
    """Un octet de temps en temps : aucune lecture n'atteint son délai, la réponse entière doit en avoir un."""
    monkeypatch.setattr(transport, "DEADLINE_S", 0.3)
    monkeypatch.setattr(tr, "HTTP_TIMEOUT_S", 0.3)
    stop = threading.Event()

    def drip(handler):
        handler.send_response(200)
        handler.send_header("Content-Length", "1000")
        handler.end_headers()
        for _ in range(100):
            handler.wfile.write(b" ")
            if stop.wait(0.05):
                return
    port, _ = serve(drip)
    started = time.monotonic()
    try:
        with pytest.raises(error) as exc:
            call(f"http://127.0.0.1:{port}/")
    finally:
        stop.set()
    assert exc.value.code == "NETWORK" and time.monotonic() - started < 3


@TRANSPORTS
@pytest.mark.parametrize("chunked", [False, True])
def test_oversized_answer_is_abandoned(serve, call, error, chunked, monkeypatch):
    monkeypatch.setattr(transport, "MAX_BYTES", 1000)

    def flood(handler):
        if not chunked:
            _send(handler, 200, b" " * 5000)
            return
        handler.protocol_version = "HTTP/1.1"
        handler.send_response(200)
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()
        for _ in range(50):
            handler.wfile.write(b"64\r\n" + b" " * 100 + b"\r\n")
        handler.wfile.write(b"0\r\n\r\n")
    port, _ = serve(flood)
    with pytest.raises(error) as exc:
        call(f"http://127.0.0.1:{port}/")
    assert exc.value.code == "NETWORK"


def test_oversized_answer_is_told_apart(serve, monkeypatch):
    """Le client Helius s'en sert pour redemander des pages plus petites."""
    monkeypatch.setattr(transport, "MAX_BYTES", 1000)
    port, _ = serve(lambda h: _send(h, 200, b" " * 5000))
    with pytest.raises(eb.ResponseTooLarge):
        _enablebanking(f"http://127.0.0.1:{port}/")
    port, _ = serve(lambda h: _send(h, 200, b" ", announced=100))
    with pytest.raises(eb.EnableBankingError) as exc:
        _enablebanking(f"http://127.0.0.1:{port}/")
    assert not isinstance(exc.value, eb.ResponseTooLarge)


@TRANSPORTS
def test_truncated_answer_is_a_network_error(serve, call, error):
    """7 octets sur 100 annoncés : jamais pris pour une réponse complète."""
    port, _ = serve(lambda h: _send(h, 200, b'{"a": 1', announced=100))
    with pytest.raises(error) as exc:
        call(f"http://127.0.0.1:{port}/")
    assert exc.value.code == "NETWORK"


@TRANSPORTS
def test_unreadable_error_body_keeps_the_status(serve, call, error):
    """Le statut (401, 429, 502…) porte l'information utile : il survit à un corps tronqué ou démesuré."""
    port, _ = serve(lambda h: _send(h, 502, b"panne", announced=1000))
    assert call(f"http://127.0.0.1:{port}/") == (502, b"")
    port, _ = serve(lambda h: _send(h, 429, b"x" * (transport.MAX_ERROR_BYTES + 1)))
    assert call(f"http://127.0.0.1:{port}/") == (429, b"")


@TRANSPORTS
def test_unreachable_service(call, error, monkeypatch):
    class Offline:
        def open(self, *args, **kwargs):
            raise OSError("hors ligne")
    monkeypatch.setattr(transport, "_opener", Offline)
    with pytest.raises(error) as exc:
        call("https://exemple.invalid/chemin-secret")
    assert (exc.value.status, exc.value.code) == (0, "NETWORK")
    assert "secret" not in str(exc.value) and "exemple" not in str(exc.value)


def test_redirect_message_is_clear():
    """Une redirection n'est pas suivie : l'erreur affichée le dit, pour chaque service."""
    def moved(*_):
        return 302, b""
    with pytest.raises(HeliusError, match="redirection inattendue"):
        HeliusClient("cle-fictive", transport=moved).epoch()
    with pytest.raises(KrakenError, match="redirection inattendue"):
        KrakenClient(API_KEY, API_SECRET, transport=moved).balance()
    assert "redirection inattendue" in eb._error(302, b"").message


# --- valeurs que SQLite ne peut pas enregistrer ----------------------------------------------------------------

def test_storable_text():
    assert storable("Café 😀") == "Café 😀"
    assert storable("Café " + chr(0xD83D)) == "Café ?"       # demi-emoji : inencodable en UTF-8


def test_error_message_of_the_bank_is_storable():
    message = eb._error(500, json.dumps({"message": "panne " + chr(0xD83D)}).encode()).message
    message.encode("utf-8")
    assert "panne ?" in message


@pytest.mark.parametrize("amount, price, expected", [
    ("2", "1.255", 251), ("0.5", "0.01", 0), ("-3", "2", -600),
    ("9999999999999.99", "1", 999999999999999), ("10000000000000", "1", None), ("-1E+13", "1", None),
    ("15E+18", "0.92", None), ("1E+400000", "1E+400000", None), ("1E+999999", "1E+999999", None)])
def test_value_cents_is_bounded(amount, price, expected):
    assert value_cents(Decimal(amount), Decimal(price)) == expected


def test_value_cents_rounding():
    assert value_cents(Decimal("1"), Decimal("0.125")) == 12
    assert value_cents(Decimal("1"), Decimal("0.125"), ROUND_HALF_UP) == 13
