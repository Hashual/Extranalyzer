"""Trade Republic dans l'application : connexion, fichier de session, actualisation, planification (faux transports,
données fictives)."""
import base64
import json
import logging
import os
import stat
import threading
from datetime import datetime, timedelta, timezone

import pytest

from app.analytics.holdings import wallet_value
from app.auth import hash_password
from app.config import Settings
from app.main import create_app
from app.sources.solana.runtime import RefreshBusy
from app.sources.traderepublic.client import TRError
from app.sources.traderepublic.runtime import ADDRESSES, LABELS, PROVIDER, LoginInvalid, NotConfigured, \
    TradeRepublicRuntime, _start_daemon, ensure_wallets, wallet_ids
from app.store.db import connect
from tests.faketr import PHONE, PIN, PROCESS_ID, FakeConnector, FakeTR, FakeWs, make_jwt
from tests.test_traderepublic_holdings import ACTION, CTO_NO, FONDS, PEA_NO, TRACKER, fixture, ticker

NOW = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)
LOGIN, POLL, SESSION = "/api/v2/auth/web/login", f"/processes/{PROCESS_ID}", "/api/v1/auth/web/session"
CODE = "/authenticator-verification"
PENDING = (200, {"status": "PENDING"})
REFRESH_1, REFRESH_2 = "refresh-fictif-1", "refresh-fictif-2"
LOGIN_COOKIE = "login-fictif-0001"
EXPIRED_MESSAGE = "session expirée : reconnectez Trade Republic"
VERSION_MESSAGE = "Trade Republic a refusé la version de l'application : mise à jour d'Extranalyzer nécessaire"
VERSION_REFUSED = (422, {"errors": [{"errorCode": "MOBILE_APP_VERSION_NOT_SUPPORTED"}]})


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def session_jwt(claims: dict | None = None) -> str:
    return make_jwt(fixture("claims.json") if claims is None else claims)


def confirmed(claims: dict | None = None, refresh: str = REFRESH_1) -> tuple:
    return (200, {"status": "CONFIRMED"}, [f"tr_session={session_jwt(claims)}; Path=/; HttpOnly",
                                           f"tr_refresh={refresh}; Path=/; HttpOnly"])


def renewed(refresh: str = REFRESH_2, claims: dict | None = None) -> tuple:
    return (200, {}, [f"tr_session={session_jwt(claims)}; Path=/", f"tr_refresh={refresh}; Path=/"])


def tr_http(poll=None, refresh=None) -> FakeTR:
    fake = FakeTR()
    fake.on("POST", LOGIN, (200, {"processId": PROCESS_ID}, [f"JSESSIONID={LOGIN_COOKIE}; Path=/"]))
    fake.on("GET", POLL, *(poll or [PENDING, confirmed()]))
    fake.on("GET", SESSION, *(refresh or [renewed()]))
    return fake


def tr_ws(script: dict | None = None) -> FakeConnector:
    """Flux fictif : `connected` à la connexion, puis `script[(type, id ou secAccNo)]` ; sans entrée, aucune réponse."""
    if script is None:
        script = {("compactPortfolioByType", PEA_NO): fixture("portfolio_pea.json"),
                  ("compactPortfolioByType", CTO_NO): fixture("portfolio_cto.json"),
                  ("ticker", f"{FONDS}.LSX"): ticker("100.004"),
                  ("ticker", f"{ACTION}.LSX"): ticker("10.255"),
                  ("ticker", f"{TRACKER}.LSX"): ticker("60.00")}

    def on_send(text: str) -> list[str]:
        if text.startswith("connect "):
            return ["connected"]
        if not text.startswith("sub "):
            return []
        _, sub_id, body = text.split(" ", 2)
        payload = json.loads(body)
        answer = script.get((payload["type"], payload.get("id") or payload.get("secAccNo")))
        return [] if answer is None else [f"{sub_id} A {json.dumps(answer)}"]

    return FakeConnector(FakeWs(on_send=on_send))


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "t.db"
    connect(path).close()
    return path


def _runner(path):
    def run(fn):
        conn = connect(path)
        try:
            return fn(conn)
        finally:
            conn.close()
    return run


def run_now(fn):
    fn()


def make_runtime(db_path, http, ws=None, session_file=None, clock=None, spawn=run_now) -> TradeRepublicRuntime:
    """Actualisation de connexion exécutée sur place (par défaut) pour des tests déterministes."""
    run = _runner(db_path)
    return TradeRepublicRuntime(run, run, http=http, connector=ws or tr_ws(), clock=clock or Clock(),
                                session_file=session_file, spawn=spawn)


def unreachable_on(fake: FakeTR, suffix: str, times: int = 1):
    """Transport qui échoue comme un réseau coupé sur les `times` premiers appels de `suffix`, puis délègue à `fake`."""
    left = [times]

    def http(method, url, headers, body):
        if url.endswith(suffix) and left[0] > 0:
            left[0] -= 1
            raise TRError(0, "NETWORK", "Trade Republic injoignable")
        return fake(method, url, headers, body)
    return http


def linked_runtime(db_path, tmp_path, http=None, ws=None, clock=None) -> TradeRepublicRuntime:
    runtime = make_runtime(db_path, http or tr_http(poll=[confirmed()]), ws, tmp_path / "traderepublic.session", clock)
    runtime.start_login(PHONE, PIN)
    assert runtime.poll_login()["status"] == "linked"
    return runtime


def snapshots(db_path) -> list[tuple[str, str, str | None]]:
    conn = connect(db_path)
    try:
        return conn.execute("SELECT w.address, s.status, s.message FROM wallet_snapshots s "
                            "JOIN wallets w ON w.id = s.wallet_id ORDER BY s.id").fetchall()
    finally:
        conn.close()


def device_ids(fake: FakeTR) -> set[str]:
    return {json.loads(base64.b64decode(r["headers"]["X-TR-Device-Info"]))["stableDeviceId"] for r in fake.requests}


# --- connexion -------------------------------------------------------------------------------------------------

def test_login_confirmed_saves_session_file_0600_and_creates_wallets(db_path, tmp_path):
    session_file = tmp_path / "traderepublic.session"
    fake = tr_http()
    runtime = make_runtime(db_path, fake, session_file=session_file)
    assert runtime.state() == {"status": "unlinked", "phone_tail": None, "message": None}
    assert runtime.start_login(PHONE, PIN)["status"] == "pending"
    assert fake.requests[0]["json"] == {"phoneNumber": PHONE, "pin": PIN}
    assert runtime.poll_login() == {"status": "pending", "phone_tail": "00", "message": None}
    assert not session_file.exists()
    assert runtime.poll_login() == {"status": "linked", "phone_tail": "00", "message": None}

    # même client pour tout le processus : l'interrogation renvoie le cookie reçu au démarrage ; un seul appareil
    polls = [r for r in fake.requests if r["url"].endswith(POLL)]
    assert len(polls) == 2 and all(f"JSESSIONID={LOGIN_COOKIE}" in r["headers"]["Cookie"] for r in polls)
    assert len(device_ids(fake)) == 1

    saved = json.loads(session_file.read_text(encoding="utf-8"))
    assert set(saved) == {"phone", "device_id", "cookies"}
    assert saved["phone"] == PHONE and {saved["device_id"]} == device_ids(fake)
    assert {"tr_session", "tr_refresh"} <= set(saved["cookies"])
    assert PIN not in {saved["phone"], saved["device_id"], *saved["cookies"].values()}
    if os.name == "posix":
        assert stat.S_IMODE(session_file.stat().st_mode) == 0o600
    assert not session_file.with_name(session_file.name + ".tmp").exists()

    conn = connect(db_path)
    rows = conn.execute("SELECT address, label, provider, savings_category_id FROM wallets ORDER BY address").fetchall()
    assert rows == [("traderepublic:cto", "Trade Republic CTO", "traderepublic", None),
                    ("traderepublic:pea", "Trade Republic PEA", "traderepublic", None)]
    assert set(wallet_ids(conn)) == {"pea", "cto"}
    kinds = {k for (k,) in conn.execute("SELECT DISTINCT kind FROM wallet_positions")}
    conn.close()
    assert kinds == {"security"}
    # actualisation de connexion : un relevé ok par enveloppe
    assert sorted(snapshots(db_path)) == [("traderepublic:cto", "ok", None), ("traderepublic:pea", "ok", None)]


def test_constants_and_ensure_wallets_is_idempotent(db_path):
    assert PROVIDER == "traderepublic"
    assert ADDRESSES == {"pea": "traderepublic:pea", "cto": "traderepublic:cto"}
    assert LABELS == {"pea": "Trade Republic PEA", "cto": "Trade Republic CTO"}
    conn = connect(db_path)
    first = ensure_wallets(conn, NOW.isoformat(), ["cto"])
    assert ensure_wallets(conn, NOW.isoformat(), ["pea", "cto"])["cto"] == first["cto"]
    assert set(wallet_ids(conn)) == {"pea", "cto"}
    assert conn.execute("SELECT COUNT(*) FROM wallets").fetchone()[0] == 2


def test_only_existing_wrappers_get_a_wallet(db_path, tmp_path):
    claims = fixture("claims.json")
    del claims["act"]["acc"]["owner"]["tax_wrapper_fr"]
    http = tr_http(poll=[confirmed(claims)], refresh=[renewed(claims=claims)])
    linked_runtime(db_path, tmp_path, http)
    conn = connect(db_path)
    assert wallet_ids(conn) == {"cto": conn.execute("SELECT id FROM wallets").fetchone()[0]}
    assert snapshots(db_path) == [("traderepublic:cto", "ok", None)]


@pytest.mark.parametrize("answer", [
    (200, {"status": "CONFIRMED"}),                                           # confirmée sans cookie de session
    confirmed({"type": "access", "act": {"acc": {"owner": {}}}}),             # claims sans aucune enveloppe
])
def test_confirmed_without_usable_session_fails(db_path, tmp_path, answer):
    session_file = tmp_path / "traderepublic.session"
    runtime = make_runtime(db_path, tr_http(poll=[answer]), session_file=session_file)
    runtime.start_login(PHONE, PIN)
    state = runtime.poll_login()
    assert state["status"] == "failed" and state["message"] == "connexion incomplète, recommencez"
    assert not session_file.exists()
    assert connect(db_path).execute("SELECT COUNT(*) FROM wallets").fetchone()[0] == 0
    with pytest.raises(NotConfigured):
        runtime.refresh("manuelle")


def test_login_timeout_fails_without_session_file(db_path, tmp_path):
    clock, fake = Clock(), tr_http(poll=[PENDING])
    session_file = tmp_path / "traderepublic.session"
    runtime = make_runtime(db_path, fake, session_file=session_file, clock=clock)
    runtime.start_login(PHONE, PIN)
    clock.advance(60)
    assert runtime.poll_login()["status"] == "pending"
    clock.advance(61)
    asked = len(fake.requests)
    assert runtime.poll_login() == {"status": "failed", "phone_tail": None,
                                    "message": "confirmation non reçue, recommencez"}
    assert len(fake.requests) == asked                   # délai dépassé : plus aucune interrogation
    assert runtime.poll_login()["status"] == "failed"    # processus oublié
    assert len(fake.requests) == asked and not session_file.exists()


def test_login_rejected_message(db_path, tmp_path):
    fake = tr_http()
    fake.on("POST", LOGIN, (401, {"errors": [{"errorCode": "AUTHENTICATION_ERROR"}]}))
    session_file = tmp_path / "traderepublic.session"
    runtime = make_runtime(db_path, fake, session_file=session_file)
    state = runtime.start_login(PHONE, PIN)
    assert state["status"] == "failed" and state["message"] == "numéro ou PIN refusé par Trade Republic"
    assert runtime.poll_login()["status"] == "failed"
    assert len(fake.requests) == 1 and not session_file.exists()


def test_login_version_rejected_and_unreachable(db_path, tmp_path):
    fake = tr_http()
    fake.on("POST", LOGIN, VERSION_REFUSED)
    runtime = make_runtime(db_path, fake, session_file=tmp_path / "traderepublic.session")
    assert runtime.start_login(PHONE, PIN) == {"status": "failed", "phone_tail": None, "message": VERSION_MESSAGE}
    fake.on("POST", LOGIN, (503, {}))
    with pytest.raises(TRError):                         # injoignable ou en panne : à la route d'en faire un 502
        runtime.start_login(PHONE, PIN)
    assert runtime.state()["status"] == "failed"


@pytest.mark.parametrize("broken,message", [("http", "erreur Trade Republic (HTTP 503)"),
                                            ("network", "Trade Republic injoignable")])
def test_start_login_error_never_freezes_a_pending_state(db_path, broken, message):
    clock, fake = Clock(), tr_http(poll=[PENDING])
    runtime = make_runtime(db_path, fake, clock=clock)
    assert runtime.start_login(PHONE, PIN)["status"] == "pending"
    if broken == "http":
        fake.on("POST", LOGIN, (503, {}))
    else:
        runtime._http = unreachable_on(fake, LOGIN)
    with pytest.raises(TRError):
        runtime.start_login(PHONE, PIN)
    assert runtime.state() == {"status": "failed", "phone_tail": None, "message": message}
    clock.advance(1000)
    asked = len(fake.requests)
    assert runtime.poll_login()["status"] == "failed" and len(fake.requests) == asked


def test_poll_network_error_keeps_process_and_its_deadline(db_path, tmp_path):
    clock, fake = Clock(), tr_http(poll=[confirmed()])
    runtime = make_runtime(db_path, unreachable_on(fake, POLL), session_file=tmp_path / "traderepublic.session",
                           clock=clock)
    runtime.start_login(PHONE, PIN)
    with pytest.raises(TRError):
        runtime.poll_login()
    assert runtime.state() == {"status": "pending", "phone_tail": "00", "message": "Trade Republic injoignable"}
    assert runtime.poll_login()["status"] == "linked"        # même processus, nouvel essai réussi

    runtime = make_runtime(db_path, unreachable_on(fake, POLL, times=99), clock=clock)
    runtime.start_login(PHONE, PIN)
    with pytest.raises(TRError):
        runtime.poll_login()
    clock.advance(121)
    assert runtime.state() == {"status": "failed", "phone_tail": None, "message": "confirmation non reçue, recommencez"}


def test_send_code_network_error_keeps_process_until_600_s(db_path):
    clock = Clock()
    fake = tr_http(poll=[(200, {"status": "AUTHENTICATOR_REQUIRED"})])
    fake.on("POST", CODE, (200, {}))
    runtime = make_runtime(db_path, unreachable_on(fake, CODE, times=99), clock=clock)
    runtime.start_login(PHONE, PIN)
    runtime.poll_login()
    with pytest.raises(TRError):
        runtime.send_code("123456")
    state = runtime.state()
    assert state["status"] == "authenticator_required" and state["message"] == "Trade Republic injoignable"
    clock.advance(601)
    assert runtime.state()["status"] == "failed"


def test_confirming_poll_returns_before_the_first_refresh(db_path, tmp_path):
    spawned, ws = [], tr_ws()
    runtime = make_runtime(db_path, tr_http(poll=[confirmed()]), ws, tmp_path / "traderepublic.session",
                           spawn=spawned.append)
    runtime.start_login(PHONE, PIN)
    assert runtime.poll_login()["status"] == "linked"
    assert len(spawned) == 1 and ws.calls == [] and snapshots(db_path) == []
    assert set(wallet_ids(connect(db_path))) == {"pea", "cto"}      # cartes créées tout de suite
    spawned[0]()
    assert sorted(s for _, s, _ in snapshots(db_path)) == ["ok", "ok"]


def test_login_refresh_after_logout_is_silent(db_path, tmp_path, caplog):
    spawned, fake = [], tr_http(poll=[confirmed()])
    runtime = make_runtime(db_path, fake, session_file=tmp_path / "traderepublic.session", spawn=spawned.append)
    runtime.start_login(PHONE, PIN)
    runtime.poll_login()
    runtime.logout()
    spawned[0]()                                         # NotConfigured avalé, rien d'écrit ni de demandé
    assert snapshots(db_path) == [] and not any(r["url"].endswith(SESSION) for r in fake.requests)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_default_spawn_runs_in_a_daemon_thread():
    done, seen = threading.Event(), []

    def job():
        seen.append(threading.current_thread())
        done.set()
    _start_daemon(job)
    assert done.wait(5)
    assert seen[0] is not threading.main_thread() and seen[0].daemon


def test_authenticator_flow(db_path, tmp_path):
    clock = Clock()
    fake = tr_http(poll=[(200, {"status": "AUTHENTICATOR_REQUIRED"}), confirmed()])
    fake.on("POST", CODE, (200, {}))
    runtime = make_runtime(db_path, fake, session_file=tmp_path / "traderepublic.session", clock=clock)
    runtime.start_login(PHONE, PIN)
    assert runtime.poll_login()["status"] == "authenticator_required"
    with pytest.raises(LoginInvalid):
        runtime.send_code("12ab56")
    clock.advance(150)                                   # la saisie du code n'est pas bornée à 120 s
    assert runtime.state()["status"] == "authenticator_required"
    assert runtime.send_code(" 123456 ")["status"] == "linked"
    (code_request,) = [r for r in fake.requests if r["url"].endswith(CODE)]
    assert code_request["json"] == {"code": "123456"}
    assert f"JSESSIONID={LOGIN_COOKIE}" in code_request["headers"]["Cookie"]
    assert len(snapshots(db_path)) == 2


def test_authenticator_process_forgotten_after_600_s(db_path, tmp_path):
    clock = Clock()
    fake = tr_http(poll=[(200, {"status": "AUTHENTICATOR_REQUIRED"})])
    fake.on("POST", CODE, (200, {}))
    runtime = make_runtime(db_path, fake, session_file=tmp_path / "traderepublic.session", clock=clock)
    runtime.start_login(PHONE, PIN)
    runtime.poll_login()
    clock.advance(601)
    asked = len(fake.requests)
    assert runtime.state()["status"] == "failed"
    assert runtime.send_code("123456")["status"] == "failed"
    assert len(fake.requests) == asked


def test_wrong_code_keeps_waiting_for_a_code(db_path, tmp_path):
    fake = tr_http(poll=[(200, {"status": "AUTHENTICATOR_REQUIRED"})])
    fake.on("POST", CODE, (400, {"errors": [{"errorCode": "INVALID_CODE"}]}))
    runtime = make_runtime(db_path, fake, session_file=tmp_path / "traderepublic.session")
    runtime.start_login(PHONE, PIN)
    runtime.poll_login()
    state = runtime.send_code("000000")
    assert state["status"] == "authenticator_required" and state["message"] == "code refusé par Trade Republic"


@pytest.mark.parametrize("phone,pin", [("12", PIN), ("+33 6 00", PIN), (PHONE, "12"), (PHONE, "12345"),
                                       (PHONE, "abcd")])
def test_start_login_rejects_malformed_phone_or_pin(db_path, phone, pin):
    fake = tr_http()
    runtime = make_runtime(db_path, fake)
    with pytest.raises(LoginInvalid):
        runtime.start_login(phone, pin)
    assert not fake.requests and runtime.state()["status"] == "unlinked"


@pytest.mark.parametrize("typed", ["06 00 00 00 00", "06.00.00.00.00", "0033600000000", "+33 6 00 00 00 00"])
def test_phone_is_normalised(db_path, typed):
    fake = tr_http()
    make_runtime(db_path, fake).start_login(typed, PIN)
    assert fake.requests[0]["json"]["phoneNumber"] == PHONE


def test_reconnect_with_pin_only_reuses_phone(db_path, tmp_path):
    fake = tr_http(poll=[confirmed()])
    runtime = make_runtime(db_path, fake)
    with pytest.raises(LoginInvalid):
        runtime.start_login(None, PIN)                   # aucun numéro enregistré
    runtime = linked_runtime(db_path, tmp_path, fake)
    fake.on("GET", SESSION, (401, {}))
    runtime.refresh("manuelle")
    assert runtime.state()["status"] == "expired"
    fake.requests.clear()
    fake.on("GET", SESSION, renewed())
    assert runtime.start_login(None, PIN)["status"] == "pending"
    assert fake.requests[0]["json"] == {"phoneNumber": PHONE, "pin": PIN}
    assert runtime.poll_login()["status"] == "linked"
    # au redémarrage aussi : le numéro vient du fichier de session
    restarted = make_runtime(db_path, fake, session_file=tmp_path / "traderepublic.session")
    fake.requests.clear()
    restarted.start_login(None, PIN)
    assert fake.requests[0]["json"]["phoneNumber"] == PHONE


# --- fichier de session ----------------------------------------------------------------------------------------

def test_startup_with_session_file_is_linked_without_network(db_path, tmp_path):
    session_file = tmp_path / "traderepublic.session"
    session_file.write_text(json.dumps({"phone": PHONE, "device_id": "appareil-fictif-0001",
                                        "cookies": {"tr_session": session_jwt(), "tr_refresh": REFRESH_1}}),
                            encoding="utf-8")
    fake = tr_http()
    runtime = make_runtime(db_path, fake, session_file=session_file)
    assert runtime.state() == {"status": "linked", "phone_tail": "00", "message": None}
    assert fake.requests == []
    assert runtime.refresh("manuelle").refreshed == 2
    (renewal,) = fake.requests
    assert f"tr_refresh={REFRESH_1}" in renewal["headers"]["Cookie"]
    assert device_ids(fake) == {"appareil-fictif-0001"}  # même appareil que lors de la connexion
    fake.requests.clear()
    runtime.start_login(None, PIN)
    assert device_ids(fake) == {"appareil-fictif-0001"}


@pytest.mark.parametrize("content", ["pas du json", json.dumps({"phone": PHONE, "device_id": "x", "cookies": {}}),
                                     json.dumps(["liste"]), json.dumps({"phone": 12, "cookies": {"tr_session": "x"}})])
def test_unreadable_session_file_is_ignored(db_path, tmp_path, content):
    session_file = tmp_path / "traderepublic.session"
    session_file.write_text(content, encoding="utf-8")
    assert make_runtime(db_path, tr_http(), session_file=session_file).state()["status"] == "unlinked"


def test_refresh_saves_rotated_cookies(db_path, tmp_path):
    fake = tr_http(poll=[confirmed()], refresh=[renewed(REFRESH_2), renewed("refresh-fictif-3")])
    runtime = linked_runtime(db_path, tmp_path, fake)
    session_file = tmp_path / "traderepublic.session"
    assert json.loads(session_file.read_text(encoding="utf-8"))["cookies"]["tr_refresh"] == REFRESH_2
    runtime.refresh("manuelle")
    renewals = [r for r in fake.requests if r["url"].endswith(SESSION)]
    assert f"tr_refresh={REFRESH_2}" in renewals[-1]["headers"]["Cookie"]
    saved = json.loads(session_file.read_text(encoding="utf-8"))
    assert saved["cookies"]["tr_refresh"] == "refresh-fictif-3" and saved["phone"] == PHONE
    if os.name == "posix":
        assert stat.S_IMODE(session_file.stat().st_mode) == 0o600


def test_session_save_failure_keeps_rotated_cookies_in_memory(db_path, tmp_path, caplog):
    fake = tr_http(poll=[confirmed()], refresh=[renewed(REFRESH_2), renewed("refresh-fictif-3")])
    runtime = make_runtime(db_path, fake, session_file=tmp_path / "traderepublic.session")

    def disk_full(*_):
        raise OSError("disque plein")
    runtime.start_login(PHONE, PIN)
    runtime.poll_login()                                 # confirmation enregistrée, puis renouvellement (REFRESH_2)
    runtime._save = disk_full
    assert runtime.refresh("manuelle").refreshed == 2   # l'échec d'écriture ne fait pas échouer la lecture
    renewals = [r for r in fake.requests if r["url"].endswith(SESSION)]
    assert f"tr_refresh={REFRESH_2}" in renewals[-1]["headers"]["Cookie"]
    assert runtime.refresh("manuelle").refreshed == 2
    renewals = [r for r in fake.requests if r["url"].endswith(SESSION)]
    assert "tr_refresh=refresh-fictif-3" in renewals[-1]["headers"]["Cookie"]   # jeton tourné gardé en mémoire
    assert "OSError" in caplog.text and runtime.state()["message"] is None


def test_logout_deletes_session_keeps_wallets_and_history(db_path, tmp_path):
    fake = tr_http(poll=[confirmed()])
    runtime = linked_runtime(db_path, tmp_path, fake)
    runtime.logout()
    assert not (tmp_path / "traderepublic.session").exists()
    assert runtime.state() == {"status": "unlinked", "phone_tail": None, "message": None}
    with pytest.raises(NotConfigured):
        runtime.refresh("manuelle")
    asked = len(fake.requests)
    runtime.scheduled_tick()                             # non relié : ne fait rien
    assert len(fake.requests) == asked
    conn = connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM wallets").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM wallet_snapshots").fetchone()[0] == 2
    with pytest.raises(LoginInvalid):
        runtime.start_login(None, PIN)                   # le numéro est oublié avec la session


# --- actualisation ---------------------------------------------------------------------------------------------

def test_refresh_with_expired_session_marks_expired_and_keeps_last_value(db_path, tmp_path):
    fake = tr_http(poll=[confirmed()])
    runtime = linked_runtime(db_path, tmp_path, fake)
    conn = connect(db_path)
    ids = wallet_ids(conn)
    before = {k: wallet_value(conn, i, NOW.date()) for k, i in ids.items()}
    conn.close()
    assert all(v is not None and v > 0 for v in before.values())

    fake.on("GET", SESSION, (401, {"errors": [{"errorCode": "UNAUTHORIZED"}]}))
    summary = runtime.refresh("manuelle")
    assert (summary.refreshed, summary.errors) == (0, 2)
    assert runtime.state() == {"status": "expired", "phone_tail": "00", "message": EXPIRED_MESSAGE}
    conn = connect(db_path)
    assert {k: wallet_value(conn, i, NOW.date()) for k, i in ids.items()} == before
    assert {e for (e,) in conn.execute("SELECT last_error FROM wallets")} == {EXPIRED_MESSAGE}
    conn.close()
    asked = len(fake.requests)
    runtime.scheduled_tick()                             # expirée : rien n'est tenté, rien n'est levé
    assert len(fake.requests) == asked
    assert (tmp_path / "traderepublic.session").exists() # le numéro reste pour la reconnexion


def test_refresh_version_rejected_message(db_path, tmp_path):
    fake = tr_http(poll=[confirmed()])
    runtime = linked_runtime(db_path, tmp_path, fake)
    fake.on("GET", SESSION, VERSION_REFUSED)
    assert runtime.refresh("manuelle").errors == 2
    assert [m for _, s, m in snapshots(db_path) if s == "error"] == [VERSION_MESSAGE] * 2
    assert runtime.state()["status"] == "linked" and runtime.state()["message"] == VERSION_MESSAGE


def test_refresh_stream_failure_records_error_then_recovers(db_path, tmp_path):
    fake = tr_http(poll=[confirmed()])
    runtime = linked_runtime(db_path, tmp_path, fake, ws=tr_ws({}))     # portefeuille sans réponse
    assert [s for _, s, _ in snapshots(db_path)] == ["error", "error"]
    assert runtime.state() == {"status": "linked", "phone_tail": "00", "message": "Trade Republic ne répond pas"}
    runtime._connector = tr_ws()
    assert runtime.refresh("manuelle").refreshed == 2
    assert runtime.state()["message"] is None


def test_refresh_recreates_removed_wallet(db_path, tmp_path):
    runtime = linked_runtime(db_path, tmp_path)
    conn = connect(db_path)
    conn.execute("DELETE FROM wallets WHERE address = 'traderepublic:pea'")
    conn.commit()
    conn.close()
    assert runtime.refresh("manuelle").refreshed == 2
    assert set(wallet_ids(connect(db_path))) == {"pea", "cto"}


def _last_errors(db_path) -> dict[str, str | None]:
    conn = connect(db_path)
    try:
        return dict(conn.execute("SELECT address, last_error FROM wallets"))
    finally:
        conn.close()


def test_refresh_without_any_account_in_claims_records_an_error(db_path, tmp_path):
    fake = tr_http(poll=[confirmed()])
    runtime = linked_runtime(db_path, tmp_path, fake)
    conn = connect(db_path)
    ids = wallet_ids(conn)
    before = {k: wallet_value(conn, i, NOW.date()) for k, i in ids.items()}
    conn.close()
    claims = fixture("claims.json")
    claims["act"]["acc"]["owner"] = {}
    fake.on("GET", SESSION, renewed(claims=claims))
    summary = runtime.refresh("manuelle")
    assert (summary.refreshed, summary.errors) == (0, 2)
    message = "réponse inattendue de Trade Republic (comptes introuvables)"
    assert _last_errors(db_path) == {"traderepublic:pea": message, "traderepublic:cto": message}
    assert [m for _, s, m in snapshots(db_path)][-2:] == [message, message]
    assert runtime.state() == {"status": "linked", "phone_tail": "00", "message": message}
    conn = connect(db_path)
    assert {k: wallet_value(conn, i, NOW.date()) for k, i in ids.items()} == before    # dernier relevé gardé
    conn.close()


def test_refresh_with_one_account_missing_records_an_error_on_its_wallet(db_path, tmp_path):
    fake = tr_http(poll=[confirmed()])
    runtime = linked_runtime(db_path, tmp_path, fake)
    claims = fixture("claims.json")
    del claims["act"]["acc"]["owner"]["tax_wrapper_fr"]
    fake.on("GET", SESSION, renewed(claims=claims))
    summary = runtime.refresh("manuelle")
    assert (summary.refreshed, summary.errors) == (1, 1)
    assert _last_errors(db_path) == {"traderepublic:pea": "compte introuvable chez Trade Republic",
                                     "traderepublic:cto": None}
    assert snapshots(db_path)[-2:] == [("traderepublic:cto", "ok", None),
                                       ("traderepublic:pea", "error", "compte introuvable chez Trade Republic")]


def test_refresh_busy(db_path, tmp_path):
    fake = tr_http(poll=[confirmed()])
    runtime = linked_runtime(db_path, tmp_path, fake)
    entered, release = threading.Event(), threading.Event()

    def slow_renewal(method, url, headers, body):
        if url.endswith(SESSION):
            entered.set()
            release.wait(5)
        return fake(method, url, headers, body)

    runtime._http = slow_renewal
    worker = threading.Thread(target=runtime.refresh, args=("planifiée",))
    worker.start()
    try:
        assert entered.wait(5)
        with pytest.raises(RefreshBusy):
            runtime.refresh("manuelle")
        runtime.scheduled_tick()                         # déjà en cours : ne lève rien
    finally:
        release.set()
        worker.join(5)
    assert runtime.refresh("manuelle").refreshed == 2


def test_scheduled_tick_skips_while_a_login_is_pending(db_path, tmp_path):
    clock, fake = Clock(), tr_http(poll=[confirmed()])
    runtime = linked_runtime(db_path, tmp_path, fake, clock=clock)
    assert runtime.start_login(None, PIN)["status"] == "pending"
    asked = len(fake.requests)
    runtime.scheduled_tick()                             # connexion en attente : rien n'est tenté
    assert len(fake.requests) == asked
    clock.advance(121)                                   # demande expirée : la synchro planifiée reprend
    runtime.scheduled_tick()
    assert any(r["url"].endswith(SESSION) for r in fake.requests[asked:])


def test_scheduled_tick_never_raises(db_path, tmp_path):
    runtime = linked_runtime(db_path, tmp_path)

    def crash(method, url, headers, body):
        raise RuntimeError("inattendu")
    runtime._http = crash
    runtime.scheduled_tick()
    assert [s for _, s, _ in snapshots(db_path)][-2:] == ["error", "error"]


def test_logs_never_contain_pin_phone_or_cookies(db_path, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    fake = tr_http()
    session_file = tmp_path / "traderepublic.session"
    runtime = make_runtime(db_path, fake, session_file=session_file)
    states = [runtime.start_login("06 00 00 00 00", PIN), runtime.poll_login(), runtime.poll_login()]
    runtime.refresh("manuelle")
    fake.on("GET", SESSION, (401, {}))
    runtime.refresh("manuelle")
    states.append(runtime.state())
    runtime.scheduled_tick()
    runtime.logout()
    states.append(runtime.state())
    conn = connect(db_path)
    totals = [t for (t,) in conn.execute("SELECT total_eur_cents FROM wallet_snapshots WHERE status = 'ok'")]
    conn.close()
    secrets = [PIN, PHONE, "600000000", LOGIN_COOKIE, REFRESH_1, REFRESH_2, session_jwt(), PEA_NO, CTO_NO, FONDS,
               ACTION, TRACKER, *(str(t) for t in totals), *(f"{t / 100:.2f}" for t in totals)]
    shown = caplog.text + json.dumps(states)
    assert totals and caplog.records                   # des relevés ont été pris et des journaux émis
    for secret in secrets:
        assert secret not in shown, secret


# --- assemblage ------------------------------------------------------------------------------------------------

def test_create_app_wires_traderepublic(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "traderepublic.session").write_text(
        json.dumps({"phone": PHONE, "device_id": "appareil-fictif-0001", "cookies": {"tr_session": session_jwt()}}),
        encoding="utf-8")
    fake = tr_http()
    settings = Settings(data_dir=data_dir, password_hash=hash_password("mot-de-passe-test"), max_upload_mb=1,
                        sync_hours=12)
    app = create_app(settings, start_mail_thread=False, traderepublic_http=fake, traderepublic_ws=tr_ws())
    runtime = app.state.traderepublic
    assert isinstance(runtime, TradeRepublicRuntime)
    assert runtime.state()["status"] == "linked" and fake.requests == []
    assert runtime.refresh("manuelle").refreshed == 2 and len(fake.requests) == 1
