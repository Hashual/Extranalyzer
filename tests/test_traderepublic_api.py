"""Section « Trade Republic » de l'onglet Connexions : routes de connexion, d'état, d'actualisation et de
déconnexion (faux transports, données fictives)."""
import logging

import pytest
from fastapi.testclient import TestClient

from app.auth import hash_password
from app.config import Settings
from app.main import create_app
from app.sources.solana.runtime import RefreshBusy
from app.sources.traderepublic.runtime import LABELS, TradeRepublicRuntime
from tests.faketr import PHONE, PIN, FakeTR
from tests.test_banque_wallets_api import H, PASSWORD
from tests.test_traderepublic_holdings import CTO_NO, PEA_NO
from tests.test_traderepublic_runtime import CODE, EXPIRED_MESSAGE, LOGIN, LOGIN_COOKIE, PENDING, REFRESH_1, \
    REFRESH_2, SESSION, Clock, confirmed, run_now, session_jwt, tr_http, tr_ws, unreachable_on

URL = "/api/tabs/banque/traderepublic"
REJECTED_MESSAGE = "numéro ou PIN refusé par Trade Republic"


def _app(tmp_path, http, ws=None) -> tuple[TestClient, TradeRepublicRuntime]:
    """Application connectée ; actualisation de connexion exécutée sur place pour des tests déterministes."""
    settings = Settings(data_dir=tmp_path / "data", password_hash=hash_password(PASSWORD), max_upload_mb=1)
    app = create_app(settings, start_mail_thread=False)
    runtime = TradeRepublicRuntime(app.state.write, app.state.write, http=http, connector=ws or tr_ws(),
                                   clock=Clock(), session_file=settings.data_dir / "traderepublic.session",
                                   spawn=run_now)
    app.state.traderepublic = runtime
    client = TestClient(app)
    assert client.post("/api/login", json={"password": PASSWORD}, headers=H).status_code == 200
    return client, runtime


def _link(client, phone=PHONE):
    r = client.post(f"{URL}/login", json={"phone": phone, "pin": PIN}, headers=H)
    assert r.status_code == 200 and r.json()["status"] == "pending"
    r = client.post(f"{URL}/login/poll", headers=H)
    assert r.status_code == 200 and r.json()["status"] == "linked"


def test_full_flow_links_and_lists_both_wallets(tmp_path):
    client, _ = _app(tmp_path, tr_http(poll=[PENDING, confirmed()]))
    assert client.get(URL).json() == {"status": "unlinked", "phone_tail": None, "message": None, "wallets": []}
    r = client.post(f"{URL}/login", json={"phone": PHONE, "pin": PIN}, headers=H)
    assert r.status_code == 200
    assert r.json() == {"status": "pending", "phone_tail": "00", "message": None}
    assert client.post(f"{URL}/login/poll", headers=H).json()["status"] == "pending"
    assert client.post(f"{URL}/login/poll", headers=H).json() == {"status": "linked", "phone_tail": "00",
                                                                   "message": None}
    status = client.get(URL).json()
    assert status["status"] == "linked" and status["phone_tail"] == "00"
    assert [(w["kind"], w["label"]) for w in status["wallets"]] == [("pea", LABELS["pea"]), ("cto", LABELS["cto"])]
    assert all(set(w) == {"kind", "id", "label", "last_sync_at", "last_error"} for w in status["wallets"])
    assert all(w["last_sync_at"] and w["last_error"] is None for w in status["wallets"])   # première lecture faite
    providers = {w["id"]: w["provider"] for w in client.get("/api/tabs/banque/wallets").json()["wallets"]}
    assert all(providers[w["id"]] == "traderepublic" for w in status["wallets"])


def test_pin_never_in_response_or_logs(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    fake = tr_http(poll=[PENDING, confirmed()])
    client, _ = _app(tmp_path, fake)
    responses = [client.post(f"{URL}/login", json={"phone": PHONE, "pin": "12a4"}, headers=H),
                 client.post(f"{URL}/login", json={"phone": PHONE, "pin": 1234}, headers=H),
                 client.post(f"{URL}/login", json={"phone": "06 00 00 00 0x", "pin": PIN}, headers=H),
                 client.post(f"{URL}/login", json={"phone": PHONE, "pin": PIN}, headers=H),
                 client.post(f"{URL}/login/code", json={"code": "98765x"}, headers=H),
                 client.post(f"{URL}/login/poll", headers=H),
                 client.post(f"{URL}/login/poll", headers=H),
                 client.get(URL),
                 client.post(f"{URL}/refresh", headers=H),
                 client.get(URL),
                 client.get("/api/tabs/banque/wallets")]
    assert [r.status_code for r in responses[:5]] == [422, 422, 422, 200, 422]
    assert responses[6].json()["status"] == "linked" and responses[8].json() == {"refreshed": 2, "errors": 0}
    login_requests = [r for r in fake.requests if r["url"].endswith(LOGIN)]
    assert len(login_requests) == 1 and login_requests[0]["json"]["pin"] == PIN    # seule saisie valide envoyée
    shown = caplog.text + "".join(r.text for r in responses)
    for secret in (PIN, "12a4", "98765x", PHONE, "600000000", LOGIN_COOKIE, REFRESH_1, REFRESH_2, session_jwt(),
                   PEA_NO, CTO_NO):
        assert secret not in shown, secret


def test_status_exposes_only_phone_tail(tmp_path):
    client, _ = _app(tmp_path, tr_http(poll=[confirmed()]))
    r = client.post(f"{URL}/login", json={"phone": "06 00 00 00 42", "pin": PIN}, headers=H)
    assert r.json()["phone_tail"] == "42"
    client.post(f"{URL}/login/poll", headers=H)
    status = client.get(URL)
    assert set(status.json()) == {"status", "phone_tail", "message", "wallets"}
    assert status.json()["phone_tail"] == "42"
    for shown in (r.text, status.text):
        assert "600000042" not in shown and "0600000042" not in shown


def test_refresh_conflict_and_not_linked(tmp_path, monkeypatch):
    client, runtime = _app(tmp_path, tr_http(poll=[confirmed()]))
    r = client.post(f"{URL}/refresh", headers=H)
    assert r.status_code == 503 and r.json()["detail"] == "compte Trade Republic non relié"
    _link(client)
    assert client.post(f"{URL}/refresh", headers=H).json() == {"refreshed": 2, "errors": 0}

    def busy(_trigger):
        raise RefreshBusy("une actualisation est déjà en cours")
    monkeypatch.setattr(runtime, "refresh", busy)
    r = client.post(f"{URL}/refresh", headers=H)
    assert r.status_code == 409 and r.json()["detail"] == "une actualisation est déjà en cours"


def test_refresh_with_expired_session_records_errors(tmp_path):
    fake = tr_http(poll=[confirmed()])
    client, _ = _app(tmp_path, fake)
    _link(client)
    fake.on("GET", SESSION, (401, {}))
    assert client.post(f"{URL}/refresh", headers=H).json() == {"refreshed": 0, "errors": 2}
    status = client.get(URL).json()
    assert status["status"] == "expired" and status["message"] == EXPIRED_MESSAGE
    assert all(w["last_error"] == EXPIRED_MESSAGE and w["last_sync_at"] for w in status["wallets"])


def test_logout(tmp_path):
    client, _ = _app(tmp_path, tr_http(poll=[confirmed()]))
    _link(client)
    session_file = tmp_path / "data" / "traderepublic.session"
    assert session_file.exists()
    assert client.delete(f"{URL}/session", headers=H).json() == {"ok": True}
    assert not session_file.exists()
    status = client.get(URL).json()
    assert (status["status"], status["phone_tail"], status["message"]) == ("unlinked", None, None)
    assert [w["kind"] for w in status["wallets"]] == ["pea", "cto"]       # cartes et historique conservés
    assert client.post(f"{URL}/refresh", headers=H).status_code == 503


def test_login_input_errors_are_422(tmp_path):
    client, _ = _app(tmp_path, tr_http())
    cases = [({"phone": "12", "pin": PIN}, "numéro de téléphone invalide"),
             ({"phone": PHONE, "pin": "123"}, "le PIN compte 4 chiffres"),
             ({"pin": PIN}, "numéro de téléphone requis")]       # aucun numéro enregistré
    for body, message in cases:
        r = client.post(f"{URL}/login", json=body, headers=H)
        assert r.status_code == 422 and r.json()["detail"] == message, body
    assert client.post(f"{URL}/login", json={"phone": PHONE}, headers=H).status_code == 422     # PIN manquant
    r = client.post(f"{URL}/login/code", json={"code": "12345"}, headers=H)
    assert r.status_code == 422 and r.json()["detail"] == "le code compte 6 chiffres"


def test_relogin_with_pin_only_uses_stored_phone(tmp_path):
    fake = tr_http(poll=[confirmed()])
    client, _ = _app(tmp_path, fake)
    _link(client)
    r = client.post(f"{URL}/login", json={"pin": PIN}, headers=H)
    assert r.status_code == 200 and r.json()["status"] == "pending" and r.json()["phone_tail"] == "00"
    assert fake.requests[-1]["json"]["phoneNumber"] == PHONE


def test_unreachable_trade_republic_is_502(tmp_path):
    fake = tr_http(poll=[PENDING])
    client, _ = _app(tmp_path, unreachable_on(fake, LOGIN))
    r = client.post(f"{URL}/login", json={"phone": PHONE, "pin": PIN}, headers=H)
    assert r.status_code == 502 and r.json()["detail"] == "Trade Republic injoignable"
    assert client.get(URL).json()["status"] == "failed"
    assert client.post(f"{URL}/login", json={"phone": PHONE, "pin": PIN}, headers=H).status_code == 200


def test_unreachable_while_polling_is_502_and_keeps_pending(tmp_path):
    fake = tr_http(poll=[PENDING, confirmed()])
    client, _ = _app(tmp_path, unreachable_on(fake, "/processes/proc-fictif-0001"))
    client.post(f"{URL}/login", json={"phone": PHONE, "pin": PIN}, headers=H)
    r = client.post(f"{URL}/login/poll", headers=H)
    assert r.status_code == 502 and r.json()["detail"] == "Trade Republic injoignable"
    assert client.get(URL).json()["status"] == "pending"
    assert client.post(f"{URL}/login/poll", headers=H).json()["status"] == "pending"


def test_authenticator_code_flow(tmp_path):
    fake = tr_http(poll=[(200, {"status": "AUTHENTICATOR_REQUIRED"}), confirmed()])
    fake.on("POST", CODE, (200, {}))
    client, _ = _app(tmp_path, fake)
    client.post(f"{URL}/login", json={"phone": PHONE, "pin": PIN}, headers=H)
    assert client.post(f"{URL}/login/poll", headers=H).json()["status"] == "authenticator_required"
    r = client.post(f"{URL}/login/code", json={"code": "123456"}, headers=H)
    assert r.status_code == 200 and r.json()["status"] == "linked"
    assert "123456" not in r.text
    assert len(client.get(URL).json()["wallets"]) == 2


def test_failed_relogin_keeps_wallets_visible(tmp_path):
    fake = tr_http(poll=[confirmed()])
    client, _ = _app(tmp_path, fake)
    _link(client)
    fake.on("POST", LOGIN, (401, {"errors": [{"errorCode": "AUTHENTICATION_ERROR"}]}))
    r = client.post(f"{URL}/login", json={"pin": PIN}, headers=H)
    assert r.status_code == 200 and r.json()["status"] == "failed" and r.json()["message"] == REJECTED_MESSAGE
    status = client.get(URL).json()
    assert status["status"] == "failed" and status["message"] == REJECTED_MESSAGE
    assert status["phone_tail"] == "00"
    assert [w["kind"] for w in status["wallets"]] == ["pea", "cto"]
    assert all(w["last_sync_at"] for w in status["wallets"])
    assert client.post(f"{URL}/refresh", headers=H).json() == {"refreshed": 2, "errors": 0}   # ancienne session
    assert client.get(URL).json()["status"] == "linked"


@pytest.mark.parametrize("method, path", [("post", "/login"), ("post", "/login/poll"), ("post", "/login/code"),
                                          ("post", "/refresh"), ("delete", "/session")])
def test_writes_require_csrf_header(tmp_path, method, path):
    client, _ = _app(tmp_path, FakeTR())
    kwargs = {"json": {"phone": PHONE, "pin": PIN, "code": "123456"}} if method == "post" else {}
    assert getattr(client, method)(f"{URL}{path}", **kwargs).status_code == 403


def test_renamed_wallet_label_is_shown(tmp_path):
    client, _ = _app(tmp_path, tr_http(poll=[confirmed()]))
    _link(client)
    pea = client.get(URL).json()["wallets"][0]
    r = client.patch(f"/api/tabs/banque/wallets/{pea['id']}", json={"label": "Mon PEA"}, headers=H)
    assert r.status_code == 200, r.text
    assert client.get(URL).json()["wallets"][0]["label"] == "Mon PEA"
