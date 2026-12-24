import json

import pytest

from app.sources.traderepublic.client import (
    AuthClient, LoginRejected, Session, SessionExpired, Stream, TRError, VersionRejected)
from tests.faketr import PHONE, PIN, PROCESS_ID, FakeConnector, FakeTR, FakeWs, make_jwt

LOGIN = "/api/v2/auth/web/login"
PROCESS = f"/api/v2/auth/web/login/processes/{PROCESS_ID}"


def test_start_login_sends_phone_pin_and_web_headers():
    fake = FakeTR().on("POST", LOGIN, (200, {"processId": PROCESS_ID}))
    assert AuthClient(fake).start_login(PHONE, PIN) == PROCESS_ID
    request = fake.requests[0]
    assert request["json"] == {"phoneNumber": PHONE, "pin": PIN}
    for header in ("X-TR-Platform", "X-TR-App-Version", "X-TR-Device-Info"):
        assert request["headers"][header]


def test_poll_pending_then_confirmed_returns_session_with_cookies():
    fake = (FakeTR().on("POST", LOGIN, (200, {"processId": PROCESS_ID}))
            .on("GET", PROCESS, (200, {"status": "PENDING"}),
                (200, {"status": "CONFIRMED"}, ["tr_session=aaa.bbb.ccc; Path=/; Max-Age=300; HttpOnly",
                                                "tr_refresh=refresh1; Path=/; Expires=Wed, 01 Jan 2031 00:00:00 GMT"])))
    auth = AuthClient(fake)
    auth.start_login(PHONE, PIN)
    assert auth.poll(PROCESS_ID) == ("pending", None)
    status, session = auth.poll(PROCESS_ID)
    assert status == "confirmed"
    assert session.cookies == {"tr_session": "aaa.bbb.ccc", "tr_refresh": "refresh1"}


def test_poll_authenticator_required_then_send_code():
    fake = (FakeTR().on("GET", PROCESS, (200, {"status": "AUTHENTICATOR_REQUIRED"}))
            .on("POST", PROCESS + "/authenticator-verification", (200, {})))
    auth = AuthClient(fake)
    assert auth.poll(PROCESS_ID) == ("authenticator_required", None)
    auth.send_code(PROCESS_ID, "123456")
    assert fake.requests[-1]["json"] == {"code": "123456"}


@pytest.mark.parametrize("status", [400, 401])
def test_login_rejected_is_typed(status):
    fake = FakeTR().on("POST", LOGIN, (status, {"errors": [{"errorCode": "BAD_CREDENTIALS"}]}))
    with pytest.raises(LoginRejected) as err:
        AuthClient(fake).start_login(PHONE, PIN)
    assert PIN not in str(err.value) and PHONE not in str(err.value)


def test_version_rejected_is_typed():
    fake = FakeTR().on("POST", LOGIN, (422, {"errors": [{"errorCode": "MOBILE_APP_VERSION_NOT_SUPPORTED"}]}))
    with pytest.raises(VersionRejected):
        AuthClient(fake).start_login(PHONE, PIN)


def test_refresh_expired_session_raises_session_expired():
    fake = FakeTR().on("GET", "/api/v1/auth/web/session", (401, {}))
    with pytest.raises(SessionExpired):
        AuthClient(fake).refresh(Session({"tr_session": "x", "tr_refresh": "y"}))


def test_refresh_merges_new_cookies_and_sends_old_ones():
    fake = FakeTR().on("GET", "/api/v1/auth/web/session", (200, {}, ["tr_session=neuf; Path=/"]))
    session = AuthClient(fake).refresh(Session({"tr_session": "ancien", "tr_refresh": "r"}))
    assert session.cookies == {"tr_session": "neuf", "tr_refresh": "r"}
    assert "tr_refresh=r" in fake.requests[0]["headers"]["Cookie"]


def test_claims_decodes_jwt_payload_without_verification():
    assert Session({"tr_session": make_jwt({"sub": "u1", "exp": 99})}).claims() == {"sub": "u1", "exp": 99}
    assert Session({}).claims() == {}
    assert Session({"tr_session": "pas-un-jwt"}).claims() == {}


def test_stream_connects_then_subscribes_and_unsubscribes():
    ws = FakeWs(["connected"], on_send=lambda t: ['2 A {"autre": 1}', '1 D {"delta": 1}', '1 A {"ok": true}']
                if t.startswith("sub 1 ") else [])
    connector = FakeConnector(ws)
    with Stream.open(connector, Session({"tr_session": "s"})) as stream:
        assert stream.request({"type": "x"}) == {"ok": True}
    assert ws.sent[0].startswith("connect 31 ") and json.loads(ws.sent[0][len("connect 31 "):])
    assert ws.sent[1:] == ['sub 1 {"type": "x"}', "unsub 1"]
    assert ws.closed
    assert connector.calls[0][1]["Cookie"] == "tr_session=s"


def test_error_frame_raises_without_payload_in_message():
    ws = FakeWs(["connected"], on_send=lambda t: ['1 E {"errors": [{"errorMessage": "secret 1234"}]}']
                if t.startswith("sub") else [])
    stream = Stream.open(FakeConnector(ws), Session({}))
    with pytest.raises(TRError) as err:
        stream.request({"type": "x"})
    assert "1234" not in str(err.value) and "secret" not in str(err.value)
    assert ws.sent[-1] == "unsub 1"


def test_stream_times_out():
    ws = FakeWs(["connected"])
    stream = Stream.open(FakeConnector(ws), Session({}))
    with pytest.raises(TRError) as err:
        stream.request({"type": "x"}, timeout=0.05)
    assert (err.value.status, err.value.code) == (0, "TIMEOUT")


def test_open_without_connected_frame_fails():
    with pytest.raises(TRError):
        Stream.open(FakeConnector(FakeWs()), Session({}))


def test_session_round_trips_json():
    session = Session({"tr_session": "a", "tr_refresh": "b"})
    assert Session.from_json(json.loads(json.dumps(session.to_json()))) == session
    assert Session.from_json({"cookies": "invalide"}) == Session({})


def test_urllib_http_maps_network_errors(monkeypatch):
    from app.sources import transport
    from app.sources.traderepublic.client import urllib_http

    class Offline:
        def open(self, *args, **kwargs):
            raise OSError("hors ligne")
    monkeypatch.setattr(transport, "_opener", Offline)
    with pytest.raises(TRError) as err:
        urllib_http("GET", "https://exemple.invalid/", {}, None)
    assert (err.value.status, err.value.code) == (0, "NETWORK")


class _RawWs:
    """Connexion brute de `websockets.sync` factice : `recv` lève l'exception donnée."""

    def __init__(self, exc: Exception | None = None, frames: list[str] | None = None):
        self.exc, self.frames = exc, list(frames or [])

    def send(self, text):
        pass

    def recv(self, timeout=None):
        if self.frames:
            return self.frames.pop(0)
        raise self.exc

    def close(self):
        pass


def _adapter_stream(raw) -> Stream:
    from app.sources.traderepublic.client import _WebsocketsConnection
    return Stream.open(lambda url, headers: _WebsocketsConnection(raw), Session({}))


def test_adapter_timeout_gives_timeout_code_for_connected_and_for_request():
    with pytest.raises(TRError) as err:
        _adapter_stream(_RawWs(TimeoutError()))
    assert err.value.code == "TIMEOUT"
    stream = _adapter_stream(_RawWs(TimeoutError(), ["connected"]))
    with pytest.raises(TRError) as err:
        stream.request({"type": "x"}, timeout=0.05)
    assert err.value.code == "TIMEOUT"


def test_adapter_connection_errors_give_network_code():
    from websockets.exceptions import ConnectionClosedError
    for exc in (OSError("coupée"), ConnectionClosedError(None, None)):
        stream = _adapter_stream(_RawWs(exc, ["connected"]))
        with pytest.raises(TRError) as err:
            stream.request({"type": "x"}, timeout=1)
        assert err.value.code == "NETWORK"


def test_stream_request_accepts_list_answers_and_rejects_scalars():
    ws = FakeWs(["connected"], on_send=lambda t: ['1 A [{"amount": 1}]'] if t.startswith("sub 1 ") else ['2 A 42'])
    with Stream.open(FakeConnector(ws), Session({})) as stream:
        assert stream.request({"type": "availableCash"}) == [{"amount": 1}]
        with pytest.raises(TRError) as error:
            stream.request({"type": "x"})
    assert error.value.code == "INVALID_JSON"
