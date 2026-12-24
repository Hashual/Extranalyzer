"""Compte Kraken : client signé, valorisation en euros, clé saisie dans l'interface, routes, Épargne (faux Kraken)."""
import json
import os
import stat
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.analytics import holdings as h
from app.analytics.periods import Period
from app.auth import hash_password
from app.config import Settings
from app.main import create_app
from app.sources.enablebanking.client import EnableBankingError
from app.sources.kraken.client import AuthError, KrakenClient, KrakenError, RateLimited
from app.sources.kraken.holdings import KNOWN_MINTS, read_account
from app.sources.kraken.runtime import KeyInvalid, KrakenRuntime, NotConfigured, account_id
from app.sources.solana import wallets as w
from app.sources.solana.holdings import SOL_MINT, Position, WalletReading
from app.store.db import connect
from tests.fakekraken import API_KEY, API_SECRET, FakeKraken
from tests.test_banque_wallets_api import ADDR_A, H, PASSWORD, _fake

NOW = datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc)
URL = "/api/tabs/banque/kraken"
BALANCES = {"XXBT": "0.0100000000", "ZEUR": "100.5000", "SOL": "2.0", "SOL.S": "1.0", "DOT.S": "10",
            "USDC": "50.00", "KFEE": "500.00", "XETH": "0.0000000000", "OBSC": "3", "ETH2.S": "0.5"}


def _kraken(balance=None):
    return FakeKraken().on("Balance", BALANCES if balance is None else balance)


def _client(fake=None):
    return KrakenClient(API_KEY, API_SECRET, transport=fake or _kraken())


# --- client ----------------------------------------------------------------------------------------------------

def test_balance_is_signed_and_nonce_increases():
    fake = _kraken()
    client = _client(fake)
    assert client.balance()["XXBT"] == "0.0100000000"
    client.balance()
    first, second = fake.calls("Balance")
    assert first["http_method"] == "POST" and first["path"] == "/0/private/Balance"
    assert first["headers"]["API-Key"] == API_KEY
    assert int(second["form"]["nonce"]) > int(first["form"]["nonce"])


def test_wrong_secret_is_refused():
    fake = FakeKraken(secret="QUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFB").on("Balance", {})
    with pytest.raises(AuthError) as exc:
        _client(fake).balance()
    assert not exc.value.permission


@pytest.mark.parametrize("code,error,permission", [
    ("EAPI:Invalid key", AuthError, False),
    ("EGeneral:Permission denied", AuthError, True),
    ("EAPI:Rate limit exceeded", RateLimited, False),
    ("EGeneral:Internal error", KrakenError, False),
])
def test_errors_are_typed(code, error, permission):
    fake = FakeKraken().error("Balance", code)
    with pytest.raises(error) as exc:
        _client(fake).balance()
    assert type(exc.value) is error
    if error is AuthError:
        assert exc.value.permission is permission
    assert API_KEY not in exc.value.message and API_SECRET not in exc.value.message


def test_http_429_and_network_errors():
    with pytest.raises(RateLimited):
        _client(FakeKraken().on("Balance", (429, {}))).balance()

    def down(*_):
        raise EnableBankingError(0, "NETWORK", "injoignable")
    with pytest.raises(KrakenError) as exc:
        KrakenClient(API_KEY, API_SECRET, transport=down).balance()
    assert exc.value.message == "Kraken injoignable"


def test_secret_must_be_base64():
    with pytest.raises(ValueError):
        KrakenClient(API_KEY, "pas du base64 !")


# --- valorisation ----------------------------------------------------------------------------------------------

def test_read_account_values_in_euros():
    fake = _kraken()
    reading = read_account(_client(fake))
    by = {(p.kind, p.symbol): p for p in reading.positions}
    assert set(by) == {("token", "BTC"), ("token", "EUR"), ("sol", "SOL"), ("stake", "SOL"), ("stake", "DOT"),
                       ("token", "USDC"), ("stake", "ETH"), ("token", "OBSC")}
    assert by[("token", "BTC")].value_eur_cents == 60_000 and by[("token", "BTC")].mint == "BTC"
    assert by[("token", "EUR")].value_eur_cents == 10_050 and by[("token", "EUR")].name == "Euro (espèces)"
    assert by[("sol", "SOL")].mint == SOL_MINT and by[("sol", "SOL")].value_eur_cents == 30_000
    assert by[("stake", "SOL")].mint == SOL_MINT and by[("stake", "SOL")].value_eur_cents == 15_000
    assert by[("stake", "DOT")].price_eur == Decimal(5)            # 6 $ / 1,2 $ par euro
    assert by[("token", "USDC")].mint == KNOWN_MINTS["USDC"] and by[("token", "USDC")].value_eur_cents == 4_600
    assert by[("stake", "ETH")].value_eur_cents == 150_000         # ETH2.S valorisé comme l'ETH
    assert by[("token", "OBSC")].price_eur is None and by[("token", "OBSC")].value_eur_cents is None
    assert by[("token", "BTC")].price_source == "kraken"
    assert reading.total_eur_cents == 274_650 and reading.unpriced_count == 1
    (ticker,) = fake.calls("Ticker")
    assert ".d" not in ticker["query"]["pair"] and "XXBTZEUR" in ticker["query"]["pair"]


def test_empty_account_makes_no_public_call():
    fake = _kraken({"ZEUR": "0.0000", "KFEE": "12.0"})
    reading = read_account(_client(fake))
    assert reading == WalletReading(positions=[], total_eur_cents=0, unpriced_count=0)
    assert not fake.calls("Ticker") and not fake.calls("AssetPairs")


def test_unknown_asset_without_assets_entry_falls_back():
    fake = _kraken({"XLTC": "1.0"})
    (position,) = read_account(_client(fake)).positions
    assert position.symbol == "LTC" and position.value_eur_cents is None



def _allocation(native: str, total: str) -> dict:
    return {"strategy_id": f"STRAT-{native}", "native_asset": native,
            "amount_allocated": {"total": {"native": total, "converted": "0"}}, "total_rewarded": {"native": "0"}}


def _earn(*items) -> dict:
    return {"converted_asset": "EUR", "total_allocated": "0", "total_rewarded": "0", "items": list(items)}


def test_earn_allocations_are_counted():
    """Les placements Earn (staking SOL, BTC rémunéré…) n'apparaissent pas dans Balance : lus dans Earn/Allocations."""
    fake = _kraken({"ZEUR": "10.0"}).on("Allocations", _earn(_allocation("SOL", "4.0"), _allocation("BTC", "0.5"),
                                                              _allocation("XXBT", "0.25"), _allocation("DOT", "0")))
    reading = read_account(_client(fake))
    by = {(p.kind, p.symbol): p for p in reading.positions}
    assert set(by) == {("token", "EUR"), ("stake", "SOL"), ("stake", "BTC")}
    assert by[("stake", "SOL")].amount == Decimal(4) and by[("stake", "SOL")].mint == SOL_MINT
    assert by[("stake", "BTC")].amount == Decimal("0.75") and by[("stake", "BTC")].value_eur_cents == 4_500_000
    assert reading.total_eur_cents == 1_000 + 60_000 + 4_500_000
    (call,) = fake.calls("Allocations")
    assert call["path"] == "/0/private/Earn/Allocations" and call["form"]["hide_zero_allocations"] == "true"


def test_earn_allocation_not_counted_twice_with_balance_suffix():
    """Si Balance montre déjà le placement (SOL.S), on garde le plus grand des deux montants, sans les additionner."""
    fake = _kraken({"SOL.S": "1.0", "DOT.S": "10"}).on("Allocations", _earn(_allocation("SOL", "3.0"),
                                                                               _allocation("DOT", "10")))
    by = {(p.kind, p.symbol): p.amount for p in read_account(_client(fake)).positions}
    assert by == {("stake", "SOL"): Decimal(3), ("stake", "DOT"): Decimal(10)}


def test_spot_mirroring_earn_allocation_is_counted_once():
    """Kraken montre parfois le même placement deux fois : sans suffixe dans Balance (TAO) et dans Earn/Allocations.
    Même actif, même quantité : une seule position, placée."""
    fake = _kraken({"SOL": "4.0", "XXBT": "0.5"}).on("Allocations", _earn(_allocation("SOL", "4.0"),
                                                                          _allocation("BTC", "0.25")))
    reading = read_account(_client(fake))
    by = {(p.kind, p.symbol): p.amount for p in reading.positions}
    assert by == {("stake", "SOL"): Decimal(4), ("token", "BTC"): Decimal("0.5"), ("stake", "BTC"): Decimal("0.25")}
    assert reading.total_eur_cents == 60_000 + 3_000_000 + 1_500_000


def test_flexible_bonded_and_variant_placements_are_counted_once():
    """Forme d'un vrai compte : Earn flexible resté dans le solde (DOT, BTC), staking lié présent des deux côtés
    (DOT.B), variante absente d'Assets (SOL03.S, le staking SOL), BTC rémunéré présent seulement dans Earn."""
    fake = _kraken({"DOT": "5", "DOT.B": "20", "SOL03.S": "4.403", "XXBT": "0.1"}).on("Allocations", _earn(
        _allocation("DOT", "5"), _allocation("DOT", "20"), _allocation("SOL", "4.403"),
        _allocation("BTC", "0.1"), _allocation("BTC", "0.05")))
    by = {(p.kind, p.symbol): p for p in read_account(_client(fake)).positions}
    assert {k: p.amount for k, p in by.items()} == {
        ("stake", "DOT"): Decimal(25), ("stake", "SOL"): Decimal("4.403"), ("stake", "BTC"): Decimal("0.15")}
    assert by[("stake", "SOL")].mint == SOL_MINT and by[("stake", "SOL")].value_eur_cents == 66_045


def test_earn_allocations_only_account_is_read():
    fake = _kraken({"ZEUR": "0"}).on("Allocations", _earn(_allocation("SOL", "2")))
    (position,) = read_account(_client(fake)).positions
    assert position.kind == "stake" and position.value_eur_cents == 30_000


@pytest.mark.parametrize("error", [(404, {"error": ["EGeneral:Unknown method"]}),
                                   (200, {"error": ["EGeneral:Permission denied"]})])
def test_earn_unavailable_keeps_balance(error):
    fake = _kraken({"ZEUR": "10.0"}).on("Allocations", error)
    assert read_account(_client(fake)).total_eur_cents == 1_000


def test_earn_rate_limit_fails_the_reading():
    """Mieux vaut un relevé en échec (réessayé plus tard) qu'un relevé sans le staking."""
    fake = _kraken({"ZEUR": "10.0"}).error("Allocations", "EAPI:Rate limit exceeded")
    with pytest.raises(RateLimited):
        read_account(_client(fake))

# --- runtime ---------------------------------------------------------------------------------------------------

@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "t.db"
    connect(path).close()
    return path


def _runners(path):
    def run(fn):
        conn = connect(path)
        try:
            return fn(conn)
        finally:
            conn.close()
    return run, run


def _runtime(db_path, fake, key_file):
    read, write = _runners(db_path)
    return KrakenRuntime(read, write, transport=fake, clock=lambda: NOW, key_file=key_file)


def test_set_key_checks_stores_and_creates_account(db_path, tmp_path):
    key_file = tmp_path / "kraken.key"
    runtime = _runtime(db_path, _kraken(), key_file)
    assert not runtime.configured and runtime.can_set_key
    runtime.set_key(f"  {API_KEY} ", API_SECRET[:20] + "\n" + API_SECRET[20:])      # clé privée collée en deux
    assert runtime.configured
    assert json.loads(key_file.read_text(encoding="utf-8")) == {"api_key": API_KEY, "api_secret": API_SECRET}
    if os.name == "posix":
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    assert not (tmp_path / "kraken.key.tmp").exists()
    conn = connect(db_path)
    (wid, label, address, provider, cat) = conn.execute(
        "SELECT w.id, w.label, w.address, w.provider, c.name FROM wallets w "
        "JOIN categories c ON c.id = w.savings_category_id").fetchone()
    assert (label, address, provider, cat) == ("Kraken", "kraken", "kraken", "Kraken")
    assert account_id(conn) == wid
    # relue au démarrage suivant
    assert _runtime(db_path, _kraken(), key_file).configured


@pytest.mark.parametrize("key,secret,message", [
    ("", API_SECRET, "clé API"),
    ("court", API_SECRET, "clé API"),
    ("cle avec des espaces dedans", API_SECRET, "clé API"),
    (API_KEY, "pas-du-base64", "clé privée"),
    (API_KEY, "QUJD", "clé privée"),                 # base64 valide mais trop court
])
def test_set_key_rejects_malformed(db_path, tmp_path, key, secret, message):
    fake = _kraken()
    runtime = _runtime(db_path, fake, tmp_path / "kraken.key")
    with pytest.raises(KeyInvalid, match=message):
        runtime.set_key(key, secret)
    assert not fake.requests and not (tmp_path / "kraken.key").exists()


@pytest.mark.parametrize("code,message", [("EAPI:Invalid key", "refusée"),
                                          ("EGeneral:Permission denied", "Query Funds")])
def test_set_key_refused_by_kraken(db_path, tmp_path, code, message):
    runtime = _runtime(db_path, FakeKraken().error("Balance", code), tmp_path / "kraken.key")
    with pytest.raises(KeyInvalid, match=message):
        runtime.set_key(API_KEY, API_SECRET)
    assert not runtime.configured and not (tmp_path / "kraken.key").exists()
    assert connect(db_path).execute("SELECT COUNT(*) FROM wallets").fetchone()[0] == 0


def test_refresh_records_snapshot_then_error(db_path, tmp_path):
    fake = _kraken()
    runtime = _runtime(db_path, fake, tmp_path / "kraken.key")
    runtime.set_key(API_KEY, API_SECRET)
    summary = runtime.refresh("manuelle")
    assert (summary.refreshed, summary.errors) == (1, 0)
    fake.error("Balance", "EAPI:Rate limit exceeded")
    summary = runtime.refresh("manuelle")
    assert (summary.refreshed, summary.errors) == (0, 1)
    conn = connect(db_path)
    data = w.overview(conn)
    (account,) = data["wallets"]
    assert account["provider"] == "kraken" and account["total_eur"] == Decimal("2746.50")
    assert account["last_error"] == "limite de requêtes Kraken atteinte, réessayez plus tard"


def test_refresh_without_key_and_clear_key(db_path, tmp_path):
    key_file = tmp_path / "kraken.key"
    runtime = _runtime(db_path, _kraken(), key_file)
    with pytest.raises(NotConfigured):
        runtime.refresh("manuelle")
    runtime.scheduled_tick()                         # sans clé : ne fait rien, n'échoue pas
    runtime.set_key(API_KEY, API_SECRET)
    runtime.refresh("manuelle")
    runtime.clear_key()
    assert not runtime.configured and not key_file.exists()
    assert connect(db_path).execute("SELECT COUNT(*) FROM wallet_snapshots").fetchone()[0] == 1   # historique gardé


def test_refresh_recreates_removed_account(db_path, tmp_path):
    runtime = _runtime(db_path, _kraken(), tmp_path / "kraken.key")
    runtime.set_key(API_KEY, API_SECRET)
    conn = connect(db_path)
    w.remove_wallet(conn, account_id(conn))
    conn.commit()
    assert runtime.refresh("manuelle").refreshed == 1
    assert account_id(connect(db_path)) is not None


def test_unreadable_stored_key_is_ignored(db_path, tmp_path):
    key_file = tmp_path / "kraken.key"
    key_file.write_text("pas du json", encoding="utf-8")
    assert not _runtime(db_path, _kraken(), key_file).configured


# --- routes ----------------------------------------------------------------------------------------------------

def _app(tmp_path, kraken):
    settings = Settings(data_dir=tmp_path / "data", password_hash=hash_password(PASSWORD), max_upload_mb=1)
    client = TestClient(create_app(settings, solana_transport=_fake(), kraken_transport=kraken))
    assert client.post("/api/login", json={"password": PASSWORD}, headers=H).status_code == 200
    return client


def _absent(response):
    assert API_KEY not in response.text and API_SECRET not in response.text


def test_routes_link_account_and_list_holdings(tmp_path):
    client = _app(tmp_path, _kraken())
    assert client.get(URL).json() == {"configured": False, "can_set_key": True, "account_id": None}
    assert client.post(f"{URL}/refresh", headers=H).status_code == 503
    r = client.put(f"{URL}/key", json={"api_key": API_KEY, "api_secret": API_SECRET}, headers=H)
    assert r.status_code == 200 and r.json()["refresh"] == {"refreshed": 1, "errors": 0}
    _absent(r)
    status = client.get(URL).json()
    assert status["configured"] is True and status["account_id"] is not None
    data = client.get("/api/tabs/banque/wallets")
    _absent(data)
    (account,) = data.json()["wallets"]
    assert account["provider"] == "kraken" and account["label"] == "Kraken"
    btc = next(p for p in account["positions"] if p["symbol"] == "BTC")
    assert btc["amount"] == "0.0100000000" and btc["price_eur"] == "60000.0"
    assert client.post(f"{URL}/refresh", headers=H).json() == {"refreshed": 1, "errors": 0}
    assert client.delete(f"{URL}/key", headers=H).json() == {"ok": True}
    assert client.get(URL).json()["configured"] is False


def test_route_rejects_bad_key(tmp_path):
    client = _app(tmp_path, FakeKraken().error("Balance", "EGeneral:Permission denied"))
    r = client.put(f"{URL}/key", json={"api_key": API_KEY, "api_secret": API_SECRET}, headers=H)
    assert r.status_code == 422 and "Query Funds" in r.json()["detail"]
    r = client.put(f"{URL}/key", json={"api_key": "court", "api_secret": API_SECRET}, headers=H)
    assert r.status_code == 422
    _absent(r)


def test_route_kraken_down_is_502(tmp_path):
    client = _app(tmp_path, FakeKraken().error("Balance", "EService:Unavailable"))
    r = client.put(f"{URL}/key", json={"api_key": API_KEY, "api_secret": API_SECRET}, headers=H)
    assert r.status_code == 502


def test_solana_refresh_ignores_kraken_account(tmp_path):
    client = _app(tmp_path, _kraken())
    client.put(f"{URL}/key", json={"api_key": API_KEY, "api_secret": API_SECRET}, headers=H)
    helius = client.app.state.solana
    assert helius.configured is False                # pas de clé Helius : la relève Solana ne touche à rien
    client.app.state.solana.client = object()        # une relève Solana ne doit jamais lire le compte Kraken
    summary = helius.refresh("manuelle")
    assert (summary.refreshed, summary.errors) == (0, 0)


# --- Épargne ---------------------------------------------------------------------------------------------------

def test_epargne_merges_same_crypto_across_sources(tmp_path):
    conn = connect(tmp_path / "e.db")
    sol_wallet = w.add_wallet(conn, "Principal", ADDR_A, "2026-11-01")
    w.record_reading(conn, sol_wallet, "2026-11-20T10:00:00+00:00", WalletReading(
        positions=[Position("sol", Decimal(1), mint=SOL_MINT, symbol="SOL", value_eur_cents=15_000),
                   Position("stake", Decimal(2), symbol="SOL", value_eur_cents=30_000)],
        total_eur_cents=45_000, unpriced_count=0))
    from app.sources.kraken.runtime import ensure_account
    kraken = ensure_account(conn, "2026-11-01")
    reading = read_account(_client())
    w.record_reading(conn, kraken, "2026-11-20T11:00:00+00:00", reading)
    conn.commit()
    d = h.dashboard(conn, Period(date(2026, 11, 1), date(2026, 11, 30)), date(2026, 11, 21))
    assert d["crypto"]["value"] == 45_000 + 274_650 and d["crypto"]["count"] == 2
    assert {p["provider"] for p in d["places"] if p["kind"] == "wallet"} == {"solana", "kraken"}
    cats = {c["key"]: c for c in d["crypto_categories"]}
    assert cats["SOL"]["value"] == 45_000 + 30_000 + 15_000          # portefeuille + Kraken (disponible et placé)
    assert cats["ETH"]["value"] == 150_000 and cats["EUR"]["value"] == 10_050
    assert cats[KNOWN_MINTS["USDC"]]["name"] == "USDC"
    by_asset = {s["name"]: s["value"] for s in d["allocation"]["by_asset"]}
    assert by_asset["SOL"] == cats["SOL"]["value"] and by_asset["ETH"] == 150_000


def _two_readings(conn):
    """Compte Kraken relevé en novembre (1 500 €) puis en décembre (2 500 €)."""
    from app.sources.kraken.runtime import ensure_account
    kraken = ensure_account(conn, "2026-11-01")
    for taken_at, btc in (("2026-11-30T23:30:00+00:00", 100_000), ("2026-12-20T08:00:00+00:00", 200_000)):
        w.record_reading(conn, kraken, taken_at, WalletReading(
            positions=[Position("token", Decimal(1), mint="BTC", symbol="BTC", value_eur_cents=btc),
                       Position("token", Decimal(1), mint=KNOWN_MINTS["USDC"], symbol="USDC", value_eur_cents=50_000)],
            total_eur_cents=btc + 50_000, unpriced_count=0))
    conn.commit()


@pytest.mark.parametrize("end, hidden, total", [
    (date(2026, 12, 31), False, 250_000), (date(2026, 11, 30), False, 150_000), (date(2026, 11, 30), True, 100_000)])
def test_epargne_positions_add_up_to_the_card(tmp_path, end, hidden, total):
    """Le détail ouvert depuis une carte est celui du relevé qui donne sa valeur, y compris sur une période passée."""
    conn = connect(tmp_path / "e.db")
    _two_readings(conn)
    w.hide_mint(conn, KNOWN_MINTS["USDC"], hidden)
    d = h.dashboard(conn, Period(end.replace(day=1), end), date(2026, 12, 24))
    (place,) = d["places"]
    (wallet,) = w.overview(conn, d["as_of"])["wallets"]
    visible = sum(p["value_eur"] for p in wallet["positions"] if not p["hidden"])
    assert place["value"] == total and visible * 100 == total and wallet["total_eur"] * 100 == total


def test_route_wallets_at_a_past_day(tmp_path):
    client = _app(tmp_path, _kraken())
    conn = connect(tmp_path / "data" / "extranalyzer.db")
    _two_readings(conn)
    conn.close()

    def total(**params):
        (wallet,) = client.get("/api/tabs/banque/wallets", params=params).json()["wallets"]
        return wallet["total_eur"], len(wallet["positions"])
    assert total() == ("2500.00", 2)                         # sans date : dernier relevé (onglet Connexions)
    assert total(at="2026-11-30") == ("1500.00", 2)
    assert total(at="2026-10-31") == (None, 0)               # pas encore suivi
    assert client.get("/api/tabs/banque/wallets", params={"at": "hier"}).status_code == 422


# --- valeurs démesurées ----------------------------------------------------------------------------------------

def test_oversized_balance_stays_unpriced(db_path, tmp_path):
    fake = _kraken({"XXBT": "99999999999999999999", "ZEUR": "100"})
    runtime = _runtime(db_path, fake, tmp_path / "kraken.key")
    runtime.set_key(API_KEY, API_SECRET)
    summary = runtime.refresh("manuelle")
    assert (summary.refreshed, summary.errors) == (1, 0)
    conn = connect(db_path)
    wallet = w.overview(conn)["wallets"][0]
    conn.close()
    assert wallet["total_eur"] == Decimal("100.00") and wallet["unpriced_count"] == 1
    btc = next(p for p in wallet["positions"] if p["symbol"] == "BTC")
    assert btc["value_eur"] is None and btc["price_eur"] == Decimal("60000.0")


def test_unstorable_reading_is_recorded_as_an_error(db_path, tmp_path, monkeypatch):
    runtime = _runtime(db_path, _kraken(), tmp_path / "kraken.key")
    runtime.set_key(API_KEY, API_SECRET)

    def failing(*_):
        raise OverflowError("Python int too large to convert to SQLite INTEGER")
    monkeypatch.setattr(w, "record_reading", failing)
    summary = runtime.refresh("manuelle")
    assert (summary.refreshed, summary.errors) == (0, 1)
    conn = connect(db_path)
    assert "OverflowError" in conn.execute("SELECT last_error FROM wallets").fetchone()[0]
    conn.close()
