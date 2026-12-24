"""Robustesse du serveur web : tailles, noms d'hôte, valeurs hors limites, erreurs internes, règles trop lentes et
écritures concurrentes (données fictives)."""
import hashlib
import logging
import sqlite3
import sys
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from importlib import resources

import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

from app import main as main_module
from app.auth import SESSION_COOKIE, Sessions, hash_password
from app.classify import rules
from app.classify.pipeline import reclassify
from app.classify.rules import create_rule, update_rule
from app.classify.seed import load_seed
from app.config import Settings, load_settings
from app.importer.service import delete_document
from app.main import create_app
from app.sources.enablebanking.link import sync
from app.store.db import connect, transactional
from app.tabs.registry import Tab

PASSWORD = "mot-de-passe-test"
H = {"X-Extranalyzer": "1"}
JSON = {**H, "Content-Type": "application/json"}
# Les deux en-têtes à la fois : h11 donne priorité au chunked, la taille annoncée ne vaut donc rien.
SMUGGLED = {"Content-Length": "20", "Transfer-Encoding": "chunked"}
HUGE = 2 ** 63                  # premier entier refusé par SQLite
JAN = {"start": "2025-01-01", "end": "2025-01-31"}


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path / "data", password_hash=hash_password(PASSWORD), max_upload_mb=1)


def _login(client):
    assert client.post("/api/login", json={"password": PASSWORD}, headers=H).status_code == 200
    return client


@pytest.fixture
def client(settings):
    return _login(TestClient(create_app(settings)))


@pytest.fixture
def db(settings, client):
    """Base de l'application : un compte courant et un livret."""
    conn = connect(settings.data_dir / "extranalyzer.db")
    conn.executescript("""
        INSERT INTO accounts(id, number, label, kind) VALUES (1, 'A1', 'Courant fictif', 'checking'),
                                                             (2, 'A2', 'Livret fictif', 'savings');
    """)
    yield conn
    conn.close()


def _add_tx(conn, label, cents=-100, account=1):
    n = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
    tx_id = conn.execute("INSERT INTO transactions(account_id, tx_key, op_date, label, label_norm, amount_cents) "
                         "VALUES (?, ?, '2025-01-05', ?, ?, ?)", (account, f"k{n}", label, label, cents)).lastrowid
    conn.commit()
    return tx_id


def _category(conn, name="Courses"):
    return conn.execute("SELECT id FROM categories WHERE name = ? AND parent_id IS NULL", (name,)).fetchone()[0]


# --- Taille des requêtes ---------------------------------------------------------------------------------------

def test_login_refuses_chunked_body_despite_a_small_content_length(settings):
    anonymous = TestClient(create_app(settings))
    r = anonymous.post("/api/login", content=iter([b"x" * 50_000]), headers={**JSON, **SMUGGLED})
    assert r.status_code == 411


@pytest.mark.parametrize("path", ["/api/upload", "/api/tabs/courses/upload", "/api/tabs/regles/test"])
def test_chunked_body_is_refused_everywhere(client, path):
    r = client.post(path, content=iter([b"x"]), headers={**JSON, **SMUGGLED})
    assert r.status_code == 411


def test_json_body_is_bounded(client):
    body = b'{"match": "contains", "pattern": "' + b"a" * (2 * 1024 * 1024) + b'"}'
    r = client.post("/api/tabs/regles/test", content=body, headers=JSON)
    assert r.status_code == 413 and "volumineuse" in r.json()["detail"]
    assert client.post("/api/tabs/regles/test", json={"match": "contains", "pattern": "a" * 1000},
                       headers=H).status_code == 200


def test_size_guard_comes_after_csrf_and_session(settings):
    anonymous = TestClient(create_app(settings))
    chunked = {"content": iter([b"x"]), "headers": {**JSON, **SMUGGLED}}
    assert anonymous.post("/api/upload", **chunked).status_code == 401
    assert anonymous.post("/api/upload", content=iter([b"x"]), headers=SMUGGLED).status_code == 403


def test_request_without_body_needs_no_content_length(client):
    r = client.delete("/api/documents/9999", headers=H)
    assert r.status_code == 404


# --- Nom d'hôte (DNS rebinding) --------------------------------------------------------------------------------

@pytest.mark.parametrize("host", ["10.8.0.1:8000", "127.0.0.1:8000", "[::1]:8000", "[fd00::1]", "localhost",
                                  "LOCALHOST:8000", "raspberrypi:8000", "pi.local", "Pi.Lan:8000", "pi.home",
                                  "pi.home.arpa:8000", "pi.internal", "app.localhost:8000", "pi.local."])
def test_local_hosts_are_accepted(settings, host):
    anonymous = TestClient(create_app(settings))
    assert anonymous.get("/healthz", headers={"Host": host}).status_code == 200
    assert anonymous.get("/", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize("host", ["attaquant.example", "attaquant.example:8000", "10.8.0.1.attaquant.example",
                                  "local.attaquant.example", "attaquantlocal.example", "attaquant.example.", "[::1"])
def test_public_hosts_are_refused(settings, host):
    anonymous = TestClient(create_app(settings))
    for r in (anonymous.get("/", headers={"Host": host}), anonymous.get("/api/meta", headers={"Host": host}),
              anonymous.post("/api/login", json={"password": PASSWORD}, headers={**H, "Host": host})):
        assert r.status_code == 421
        assert "EXTRANALYZER_ALLOWED_HOSTS" in r.json()["detail"]
        assert r.headers["x-content-type-options"] == "nosniff" and "set-cookie" not in r.headers


def test_allowed_hosts_come_from_the_configuration(tmp_path, monkeypatch):
    for name in ("EXTRANALYZER_PASSWORD_FILE", "EXTRANALYZER_MAX_UPLOAD_MB", "EXTRANALYZER_EB_APP_ID",
                 "EXTRANALYZER_ALLOWED_HOSTS", "EXTRANALYZER_EB_REDIRECT_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EXTRANALYZER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("EXTRANALYZER_PASSWORD", PASSWORD)
    assert load_settings().allowed_hosts == frozenset()

    monkeypatch.setenv("EXTRANALYZER_ALLOWED_HOSTS", " Comptes.example.test, https://autre.example.test:8443/ [ ")
    monkeypatch.setenv("EXTRANALYZER_EB_REDIRECT_URL", "https://banque.example.test/bank/callback")
    loaded = load_settings()
    assert loaded.allowed_hosts == {"comptes.example.test", "autre.example.test", "banque.example.test"}
    anonymous = TestClient(create_app(loaded))
    for host in ("comptes.example.test", "COMPTES.example.test:8000", "autre.example.test", "banque.example.test:443"):
        assert anonymous.get("/healthz", headers={"Host": host}).status_code == 200, host
    assert anonymous.get("/healthz", headers={"Host": "example.test"}).status_code == 421


# --- Connexion : un seul calcul scrypt à la fois ---------------------------------------------------------------

def test_login_hashes_one_password_at_a_time(settings, monkeypatch):
    app = create_app(settings)
    lock, running, peak = threading.Lock(), 0, 0
    real = hashlib.scrypt

    def slow_scrypt(*args, **kwargs):
        nonlocal running, peak
        with lock:
            running += 1
            peak = max(peak, running)
        time.sleep(0.02)
        with lock:
            running -= 1
        return real(*args, **kwargs)

    monkeypatch.setattr(hashlib, "scrypt", slow_scrypt)

    def attempt(i):
        return TestClient(app, client=(f"10.0.0.{i}", 50000)).post("/api/login", json={"password": "faux"},
                                                                   headers=H).status_code

    with ThreadPoolExecutor(20) as pool:
        codes = set(pool.map(attempt, range(1, 21)))
    assert peak == 1 and codes <= {401, 503}
    _login(TestClient(app, client=("10.0.0.99", 50000)))


def test_busy_login_answers_503_and_still_counts_the_attempt(settings, monkeypatch):
    app = create_app(settings)
    monkeypatch.setattr(main_module, "LOGIN_WAIT_S", 0.01)
    started, release = threading.Event(), threading.Event()
    real = hashlib.scrypt

    def blocked_scrypt(*args, **kwargs):
        started.set()
        release.wait(10)
        return real(*args, **kwargs)

    monkeypatch.setattr(hashlib, "scrypt", blocked_scrypt)
    first = TestClient(app, client=("10.0.0.1", 50000))
    with ThreadPoolExecutor(1) as pool:
        pending = pool.submit(first.post, "/api/login", json={"password": PASSWORD}, headers=H)
        try:
            assert started.wait(10)
            other = TestClient(app, client=("10.0.0.2", 50000))
            answers = [other.post("/api/login", json={"password": PASSWORD}, headers=H) for _ in range(6)]
        finally:
            release.set()
        assert pending.result().status_code == 200
    assert [r.status_code for r in answers] == [503] * 5 + [429]
    assert "occupé" in answers[0].json()["detail"] and "set-cookie" not in answers[0].headers


def test_logout_succeeds_even_if_the_revocation_cannot_be_saved(client, monkeypatch, caplog):
    """Disque plein : le jeton est déjà révoqué en mémoire, le navigateur doit quand même oublier le sien."""
    token = client.cookies[SESSION_COOKIE]

    def full(self):
        raise OSError("disque plein")
    monkeypatch.setattr(Sessions, "_save_revoked", full)
    with caplog.at_level(logging.WARNING, logger="app.main"):
        r = client.post("/api/logout", headers=H)
    assert r.status_code == 200 and SESSION_COOKIE in r.headers["set-cookie"]
    assert SESSION_COOKIE not in client.cookies
    assert client.get("/api/meta", headers={"Cookie": f"{SESSION_COOKIE}={token}"}).status_code == 401
    assert "déconnexion" in caplog.text and token not in caplog.text


# --- Erreurs internes et en-têtes ------------------------------------------------------------------------------

def _broken_tab(monkeypatch, exc):
    router = APIRouter()

    @router.get("/casse")
    def casse():
        raise exc

    module = types.ModuleType("app.tabs.casse")
    module.TAB = Tab("casse", "Cassé", 1, router)
    monkeypatch.setitem(sys.modules, "app.tabs.casse", module)


def test_internal_error_is_json_with_security_headers(settings, monkeypatch, caplog):
    _broken_tab(monkeypatch, RuntimeError("détail interne fictif"))
    c = _login(TestClient(create_app(settings, ["casse"])))
    with caplog.at_level(logging.ERROR, logger="app.main"):
        r = c.get("/api/tabs/casse/casse")
    assert r.status_code == 500 and r.json() == {"detail": "erreur interne du serveur"}
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["cache-control"] == "no-store"
    assert "détail interne fictif" in caplog.text                  # la cause reste dans le journal


def test_overflow_of_a_computation_stays_an_internal_error(settings, monkeypatch):
    """Seul le dépassement de SQLite vient d'une saisie : un calcul qui déborde est un défaut, à ne pas masquer."""
    _broken_tab(monkeypatch, OverflowError("math range error"))
    c = _login(TestClient(create_app(settings, ["casse"])))
    assert c.get("/api/tabs/casse/casse").status_code == 500


def test_pages_forbid_native_forms_and_foreign_embedding(client):
    for path in ("/", "/bank/callback", "/api/meta", "/static/app.js"):
        r = client.get(path)
        assert "form-action 'none'" in r.headers["content-security-policy"], path
        assert r.headers["cross-origin-resource-policy"] == "same-origin", path


def test_pages_are_revalidated_after_a_deployment(client):
    for path in ("/", "/bank/callback", "/static/app.js"):
        r = client.get(path)
        assert r.headers["cache-control"] == "no-cache", path
    again = client.get("/static/app.js", headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304 and again.headers["cache-control"] == "no-cache"


# --- Valeurs hors limites --------------------------------------------------------------------------------------

@pytest.mark.parametrize("method, url, body", [
    ("GET", "/api/tabs/transactions/list?category=%C2%B2", None),
    ("GET", f"/api/tabs/transactions/list?category={'9' * 5000}", None),
    ("GET", f"/api/tabs/transactions/list?category={HUGE}", None),
    ("GET", f"/api/tabs/transactions/list?accounts={HUGE}", None),
    ("GET", f"/api/tabs/transactions/export.csv?accounts={HUGE}", None),
    ("GET", f"/api/tabs/overview/summary?accounts={HUGE}", None),
    ("GET", f"/api/tabs/categories/{HUGE}", None),
    ("POST", f"/api/tabs/transactions/{HUGE}/category", {"category_id": None}),
    ("DELETE", f"/api/documents/{HUGE}", None),
    ("POST", f"/api/sections/{HUGE}/resolve", {"accept": True}),
    ("PATCH", f"/api/tabs/regles/{HUGE}", {"priority": 1}),
    ("DELETE", f"/api/tabs/regles/{HUGE}", None),
    ("POST", "/api/tabs/regles", {"pattern": "x", "match": "contains", "category_id": HUGE}),
    ("POST", "/api/tabs/regles", {"pattern": "x", "match": "contains", "category_id": 1, "priority": HUGE}),
    ("POST", "/api/tabs/regles/test", {"pattern": "a{4294967296}", "match": "regex"}),
    ("POST", "/api/tabs/regles/test", {"pattern": "(" * 2000 + ")" * 2000, "match": "regex"}),
    ("POST", "/api/tabs/regles", {"pattern": "a{4294967296}", "match": "regex", "category_id": 1}),
])
def test_out_of_range_values_are_refused_cleanly(client, method, url, body):
    if method == "GET":
        url += ("&" if "?" in url else "?") + "start=2025-01-01&end=2025-01-31"
    r = client.request(method, url, json=body, headers=H)
    assert r.status_code in (404, 422), r.text
    assert r.json()["detail"]


def test_out_of_range_identifier_is_logged_without_its_value(client, caplog):
    with caplog.at_level(logging.WARNING, logger="app.main"):
        r = client.delete(f"/api/tabs/regles/{HUGE}", headers=H)
    assert r.status_code == 422 and r.json()["detail"] == "valeur hors limites"
    [record] = [r for r in caplog.records if r.name == "app.main"]
    assert "app.tabs.regles.remove_rule" in record.getMessage() and str(HUGE) not in record.getMessage()


# --- Plages de dates -------------------------------------------------------------------------------------------

PERIOD_ROUTES = ["/api/tabs/overview/summary", "/api/tabs/budget/summary", "/api/tabs/budget/insights",
                 "/api/tabs/categories/tree", "/api/tabs/courses/summary", "/api/tabs/epargne/dashboard",
                 "/api/tabs/transactions/list", "/api/tabs/a_classer/list"]


@pytest.mark.parametrize("path", PERIOD_ROUTES)
def test_absurd_periods_are_refused(client, path):
    for start, end in (("0202-01-01", "2026-12-31"), ("0001-01-01", "0001-01-31"), ("9999-12-01", "9999-12-31"),
                       ("1899-12-31", "1900-01-31"), ("2200-12-01", "2201-01-01"), ("1970-01-01", "2026-12-31")):
        r = client.get(path, params={"start": start, "end": end})
        assert r.status_code == 422 and r.json()["detail"].startswith("période : "), (start, end, r.text)
    r = client.get(path, params={**JAN, "cstart": "0202-01-01", "cend": "0202-01-31"})
    assert r.status_code == 422 and r.json()["detail"].startswith("période de comparaison : ")


@pytest.mark.parametrize("path", PERIOD_ROUTES)
def test_long_and_remote_periods_are_accepted(client, path):
    for start, end in (("1980-01-01", "2029-12-31"), ("1900-01-01", "1900-01-31"), ("2200-12-01", "2200-12-31")):
        assert client.get(path, params={"start": start, "end": end}).status_code == 200, (start, end)


# --- Règles : expressions régulières trop lentes ---------------------------------------------------------------

SLOW = [r"(\w+\s?)+:", r"(\w+\s?){20}:", "(a|a)*b", "(CB|PRLV .*)+X", ".*.*.*.*X", r".*\w+.*X", "(.*)(.*)(.*)X",
        "(?:.*){3}X", ".*a?.*a?.*X", ".*..*..*X", "[A-Z]*[A-Z]*[A-Z]*X", "(?=.*.*.*X)A", ".{0,50}.{0,50}.{0,50}X"]
FAST = ["CB.*VILLE.*", "^PRLV (EDF|ENGIE)", r"\d{5}", r"X \d+$", "^cb", "PRLV.*EDF.*CLIENT.*REF.*Z",
        "(SUPER|HYPER)? ?U", r"\w+\s+\w+", r"CB.*\d+.*PARIS", r"(\d{2}/)+", "MAGASIN.?ALPHA", r"(\w+ ){2}BETA",
        "(?i:cb).*"]


@pytest.mark.parametrize("pattern", SLOW)
def test_slow_regex_is_refused(client, pattern):
    started = time.perf_counter()
    for url, extra in (("/api/tabs/regles/test", {}), ("/api/tabs/regles", {"category_id": 1})):
        r = client.post(url, json={"pattern": pattern, "match": "regex", **extra}, headers=H)
        assert r.status_code == 422 and "expression régulière trop lente" in r.json()["detail"], r.text
    assert time.perf_counter() - started < 5


@pytest.mark.parametrize("pattern", FAST)
def test_ordinary_regex_is_accepted(client, pattern):
    r = client.post("/api/tabs/regles/test", json={"pattern": pattern, "match": "regex"}, headers=H)
    assert r.status_code == 200, r.text


def test_long_regex_is_refused_but_not_long_text(client):
    url = "/api/tabs/regles/test"
    r = client.post(url, json={"pattern": "a" * 201, "match": "regex"}, headers=H)
    assert r.status_code == 422 and "200" in r.json()["detail"]
    assert client.post(url, json={"pattern": "a" * 200, "match": "regex"}, headers=H).status_code == 200
    assert client.post(url, json={"pattern": "a" * 201, "match": "contains"}, headers=H).status_code == 200


def test_slow_text_pattern_is_not_a_regex(client):
    r = client.post("/api/tabs/regles/test", json={"pattern": ".*.*.*.*X", "match": "contains"}, headers=H)
    assert r.status_code == 200


def test_seed_rules_pass_the_check(tmp_path):
    conn = connect(tmp_path / "seed.db")
    try:
        with resources.as_file(resources.files("app.classify").joinpath("rules.seed.toml")) as seed:
            load_seed(conn, seed)
        installed = conn.execute("SELECT pattern, match, direction FROM rules").fetchall()
    finally:
        conn.close()
    assert installed
    for pattern, match, direction in installed:
        rules._validate(pattern, match, direction)


def test_unexpected_regex_tree_does_not_block_a_valid_pattern(monkeypatch):
    """L'analyse lit un module privé de Python : s'il change, un motif valable reste accepté."""
    monkeypatch.setattr(rules, "_scan", lambda *args: 1 / 0)
    rules._validate("CB.*VILLE", "regex", None)


def test_existing_slow_rule_still_works_and_can_be_edited(db):
    """Une règle déjà en base n'est jamais écartée : ses opérations repasseraient sans prévenir « à classer »."""
    tx = _add_tx(db, "AB:")
    rule = db.execute("INSERT INTO rules(pattern, match, category_id, priority) VALUES (?, 'regex', ?, 10)",
                      (r"(\w+\s?)+:", _category(db))).lastrowid
    reclassify(db)
    assert db.execute("SELECT rule_id FROM transactions WHERE id = ?", (tx,)).fetchone()[0] == rule
    update_rule(db, rule, pattern=r"(\w+\s?)+:", category_id=_category(db, "Loisirs"), priority=20)
    assert db.execute("SELECT category_id FROM transactions WHERE id = ?", (tx,)).fetchone()[0] == _category(
        db, "Loisirs")
    with pytest.raises(ValueError, match="trop lente"):
        update_rule(db, rule, pattern=r"(\w+\s?)+;")


def test_same_label_is_matched_once(db, client, monkeypatch):
    for _ in range(30):
        _add_tx(db, "CB MAGASIN FICTIF", -500)
    _add_tx(db, "CB MAGASIN FICTIF", 500)
    _add_tx(db, "CB MAGASIN FICTIF", -500, account=2)
    calls = []
    real = rules._matches
    monkeypatch.setattr(rules, "_matches", lambda rule, *args: calls.append(args) or real(rule, *args))
    db.execute("DELETE FROM rules")
    create_rule(db, "MAGASIN", "contains", _category(db), direction="debit", account_id=1)
    db.commit()
    assert len(calls) == 3                             # débit, crédit et autre compte : trois cas distincts
    assert db.execute("SELECT COUNT(*) FROM transactions WHERE classified_by = 'rule'").fetchone()[0] == 30
    r = client.post("/api/tabs/regles/test", json={"pattern": "magasin", "match": "regex", "direction": "debit"},
                    headers=H).json()
    assert r == {"labels": ["CB MAGASIN FICTIF"], "total": 1, "tx_count": 31}


# --- Écritures concurrentes ------------------------------------------------------------------------------------

@pytest.fixture
def busy(db, settings):
    """Pendant le test, une autre connexion garde le verrou d'écriture une demi-seconde, puis valide."""
    _add_tx(db, "OP FICTIVE")
    db.execute("INSERT INTO documents(id, sha256, filename, stored_path, parser, statement_date, imported_at) "
               "VALUES (1, 'abc', 'fictif.pdf', 'fictif.pdf', 'test', '2025-01-31', '2025-02-01T00:00:00')")
    db.commit()
    held = threading.Event()

    def hold():
        other = connect(settings.data_dir / "extranalyzer.db")
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("UPDATE transactions SET label = 'AUTRE'")
            held.set()
            time.sleep(0.5)
            other.commit()
        finally:
            other.close()

    thread = threading.Thread(target=hold)
    thread.start()
    assert held.wait(10)
    yield db
    thread.join()


def test_transactional_waits_for_a_concurrent_write(busy):
    def read_then_write(conn: sqlite3.Connection):
        label = conn.execute("SELECT label FROM transactions").fetchone()[0]
        conn.execute("UPDATE transactions SET label = label || ' MODIFIE'")
        return label

    assert transactional(read_then_write)(busy) == "AUTRE"
    assert busy.execute("SELECT label FROM transactions").fetchone()[0] == "AUTRE MODIFIE"


def test_document_deletion_waits_for_a_concurrent_write(busy, tmp_path):
    report = delete_document(busy, 1, tmp_path, lambda conn, ids: None)
    assert report is not None and report.document_id == 1


def test_bank_sync_waits_for_a_concurrent_write(busy):
    summary = sync(lambda fn: fn(busy), lambda fn: fn(busy), None, "planifiée", lambda conn, ids: None,
                   lambda: datetime(2025, 2, 1, tzinfo=timezone.utc))
    assert busy.execute("SELECT COUNT(*) FROM sync_runs WHERE id = ?", (summary.run_id,)).fetchone()[0] == 1


def test_classifications_sent_together_wait_their_turn(db, client, monkeypatch):
    """Validations enchaînées dans « À classer » : le verrou de SQLite abandonne au bout d'un délai, le nôtre non."""
    for label in ("CB UN", "CB DEUX", "CB TROIS"):
        _add_tx(db, label)
    category = _category(db)
    monkeypatch.setattr("app.store.db.BUSY_TIMEOUT_S", 0.2)
    monkeypatch.setattr("app.tabs.a_classer.reclassify", lambda conn: time.sleep(0.5))

    def classify(label):
        return client.post("/api/tabs/a_classer/classify", headers=H, params={**JAN, "accounts": "1"},
                           json={"label_norm": label, "category_id": category, "create_rule": False}).status_code
    with ThreadPoolExecutor(3) as pool:
        assert list(pool.map(classify, ("CB UN", "CB DEUX", "CB TROIS"))) == [200, 200, 200]


def test_database_side_files_stay_between_two_requests(settings):
    """Recréés à chaque requête, ils rendraient l'application illisible dès que le disque est plein."""
    side = settings.data_dir / "extranalyzer.db-shm"
    with TestClient(create_app(settings, start_mail_thread=False)) as client:
        _login(client)
        assert client.get("/api/meta").status_code == 200 and side.exists()
    assert not side.exists()
