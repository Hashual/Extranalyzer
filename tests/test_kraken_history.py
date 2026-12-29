"""Historique Kraken importé (« Registres ») : lecture du fichier, cours passés, origine du gain. Données fictives."""
import io
import zipfile
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.analytics import holdings as h
from app.analytics.kraken_costs import replay
from app.analytics.periods import Period
from app.auth import hash_password
from app.classify.savings_target import savings_category_named
from app.config import Settings
from app.main import create_app
from app.sources.kraken import ledger
from app.sources.kraken.runtime import KrakenRuntime
from app.store.db import connect
from tests.fakekraken import API_KEY, API_SECRET, FakeKraken
from tests.test_banque_wallets_api import H, PASSWORD
from tests.test_epargne_places import _account, _read, _transfer, _wallet

HEADER = "txid,refid,time,type,subtype,aclass,asset,wallet,amount,fee,balance"
TODAY = date(2026, 12, 24)
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
READ_AT = "2026-12-24T08:00:00+00:00"
YEAR = Period(date(2026, 1, 1), date(2026, 12, 31))

# 1 000 € versés ; 500 € de SOL et 400 € de BTC achetés avec 1 % de frais ; le SOL, tombé à 60 €, est échangé contre de l'ETH ;
# 0,002 BTC part vers un autre portefeuille ; un placement et une récompense en ETH.
STORY = [
    ("L01", "D1", "2026-12-01 08:00:00", "deposit", "", "ZEUR", "1000", "0"),
    ("L02", "T1", "2026-12-01 09:00:00", "spend", "", "ZEUR", "-500", "5"),
    ("L03", "T1", "2026-12-01 09:00:00", "receive", "", "SOL", "5", "0"),
    ("L04", "T2", "2026-12-01 10:00:00", "spend", "", "ZEUR", "-400", "4"),
    ("L05", "T2", "2026-12-01 10:00:00", "receive", "", "XXBT", "0.008", "0"),
    ("L06", "T3", "2026-12-10 09:30:00", "spend", "", "SOL", "-5", "0"),
    ("L07", "T3", "2026-12-10 09:30:00", "receive", "", "XETH", "0.15", "0.0015"),
    ("L08", "W1", "2026-12-12 11:00:00", "withdrawal", "", "XXBT", "-0.002", "0.0001"),
    ("L09", "E1", "2026-12-13 08:00:00", "earn", "allocation", "XETH", "-0.1", "0"),
    ("L10", "E1", "2026-12-13 08:00:00", "earn", "allocation", "ETH.F", "0.1", "0"),
    ("L11", "R1", "2026-12-20 02:00:00", "earn", "reward", "ETH.F", "0.0005", "0.0001"),
]


def _csv(rows, header=HEADER):
    names = header.split(",")
    known = ("txid", "refid", "time", "type", "subtype", "asset", "amount", "fee")
    lines = [",".join(f'"{n}"' for n in names)]
    for row in rows:
        cells = {"aclass": "currency", "wallet": "spot / main", "balance": "0", **dict(zip(known, row))}
        lines.append(",".join(f'"{cells.get(n, "")}"' for n in names))
    return ("\n".join(lines) + "\n").encode()


def _candles(prices, minutes=60, days=20):
    """Bougies jusqu'à NOW ; `prices` : [(date ISO, cours)] croissants, chaque cours valant à partir de sa date."""
    start = NOW - timedelta(days=days)
    rows, step = [], timedelta(minutes=minutes)
    while start <= NOW:
        price = [p for day, p in prices if day <= start.isoformat()[:len(day)]][-1:] or [prices[0][1]]
        rows.append([int(start.timestamp()), "1", "1", "1", str(price[0]), str(price[0]), "10", 5])
        start += step
    return rows


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    yield c
    c.close()


# --- lecture du fichier --------------------------------------------------------------------------------------------

def test_columns_are_read_by_name_in_any_order():
    rows = ledger.parse(_csv(STORY))
    assert len(rows) == 11 and rows[1].amount == Decimal(-500) and rows[1].fee == Decimal(5)
    assert rows[0].at == "2026-12-01T08:00:00+00:00"
    old = "txid,refid,time,type,subtype,aclass,asset,amount,fee,balance"
    new = "txid,refid,time,type,subtype,aclass,subclass,asset,wallet,amount,fee,balance,amountusd"
    shuffled = "fee,asset,amount,time,refid,txid,type,subtype"
    assert ledger.parse(_csv(STORY, old)) == ledger.parse(_csv(STORY, new)) == ledger.parse(_csv(STORY, shuffled)) == rows


def test_zip_and_bom_are_accepted_and_pending_rows_skipped():
    pending = [("", "D1", "2026-12-01 07:59:00", "deposit", "", "ZEUR", "1000", "0"), *STORY]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("ledgers.csv", b"\xef\xbb\xbf" + _csv(pending))
    assert ledger.parse(buffer.getvalue()) == ledger.parse(_csv(STORY))


@pytest.mark.parametrize("data,reason", [
    (b"%PDF-1.7 ...", "PDF"),
    (b"PK\x03\x04abc", "ZIP"),
    (b"date;libelle\n1;2\n", "tableur"),
    (b"nom,prenom\na,b\n", "Registres"),
    (b"\xff\xfe\x00\x01", "Registres"),
    (b'"txid","ordertxid","pair","time","type","price","cost","fee","vol"\n', "Transactions"),
    (_csv([]), "vide"),
    (_csv([("L1", "R1", "01/12/2026", "deposit", "", "ZEUR", "10", "0")]), "ligne 2"),
    (_csv([("L1", "R1", "2026-12-01 08:00:00", "deposit", "", "ZEUR", "10,5", "0")]), "ligne 2"),
    (_csv([("L1", "R1", "2026-12-01 08:00:00", "deposit", "", "ZEUR", "NaN", "0")]), "ligne 2"),
    (_csv(STORY)[:-20], "ligne 12"),
])
def test_unusable_files_are_refused_with_a_reason(data, reason):
    with pytest.raises(ledger.LedgerError, match=reason):
        ledger.parse(data)


def test_zip_bomb_is_refused():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("ledgers.csv", b"0" * 200_000)
    with pytest.raises(ledger.LedgerError, match="volumineux"):
        ledger.parse(buffer.getvalue(), max_bytes=100_000)


@pytest.mark.parametrize("code,name", [("XXBT", "BTC"), ("XBT.B", "BTC"), ("ZEUR", "EUR"), ("EUR.HOLD", "EUR"), ("SOL03.S", "SOL"),
                                       ("DOT28.S", "DOT"), ("ETH2.S", "ETH"), ("ZETA", "ZETA"), ("XXDG", "DOGE"), ("EURC", "EURC")])
def test_symbols(code, name):
    assert ledger.symbol(code) == name


def test_importing_twice_adds_only_new_rows(conn):
    wallet = _wallet(conn)
    assert ledger.store(conn, wallet, ledger.parse(_csv(STORY[:6]))) == 6
    assert ledger.store(conn, wallet, ledger.parse(_csv(STORY))) == 5
    assert ledger.store(conn, wallet, ledger.parse(_csv(STORY))) == 0
    assert [e.txid for e in ledger.load(conn, wallet)] == [row[0] for row in STORY]


# --- frais, échanges et transferts ---------------------------------------------------------------------------------------

def _events(rows, **prices):
    """prices : txid=cours en euros."""
    entries = [e if e.txid not in prices else ledger.Entry(**{**e.__dict__, "price_eur": Decimal(prices[e.txid])})
               for e in ledger.parse(_csv(rows))]
    return ledger.events(entries)


def test_story_is_split_between_fees_exchange_and_transfer():
    book = replay(_events(STORY, L06="60", L07="2000", L08="45000"))
    assert book.paid_in == 1000
    # 5 € + 4 € d'achats, 1 % de l'échange (300 €), et 0,0001 BTC de retrait à son prix d'achat (50 000 €)
    assert book.fees == Decimal("17") and book.realized == Decimal("-200") and book.sent_out == Decimal("100")
    assert book.held["EUR"] == 91 and book.held["SOL"] == 0 and book.held["ETH"] == Decimal("0.1489")
    assert book.cost["ETH"] == Decimal("297") and book.cost["BTC"] == Decimal("295") and book.cost["SOL"] == 0
    assert book.rewards["ETH"] == Decimal("0.0004") and not book.short and not book.unpriced
    # tout l'argent versé se retrouve : espèces, prix d'achat restants, frais, pertes et envoi
    assert 91 + 297 + 295 + 17 + 200 + 100 == 1000


def test_placing_and_cancelled_withdrawal_change_nothing():
    rows = [STORY[0], ("A1", "S1", "2026-12-02 08:00:00", "transfer", "spottostaking", "SOL", "-2", "0"),
            ("A2", "S2", "2026-12-02 08:00:01", "transfer", "stakingfromspot", "SOL.S", "2", "0"),
            ("A3", "W9", "2026-12-03 08:00:00", "withdrawal", "", "ZEUR", "-50", "1"),
            ("A4", "W9", "2026-12-03 09:00:00", "withdrawal", "", "ZEUR", "50", "-1")]
    book = replay(_events(rows))
    assert book.paid_in == 1000 and book.fees == 0 and book.held["EUR"] == 1000 and book.held["SOL"] == 0
    assert not book.moves and not book.exchanges


def test_stable_coin_gives_the_value_of_an_exchange():
    rows = [STORY[0], ("B1", "X1", "2026-12-02 08:00:00", "spend", "", "ZEUR", "-100", "0"),
            ("B2", "X1", "2026-12-02 08:00:00", "receive", "", "EURC", "100", "0"),
            ("B3", "X2", "2026-12-03 08:00:00", "spend", "", "EURC", "-60", "0"),
            ("B4", "X2", "2026-12-03 08:00:00", "receive", "", "NEAR", "30", "0"),
            ("B5", "X3", "2026-12-04 08:00:00", "spend", "", "NEAR", "-30", "0"),
            ("B6", "X3", "2026-12-04 08:00:00", "receive", "", "EURC", "45", "0")]
    book = replay(_events(rows, B3="1", B4="1.9", B5="1.6", B6="1"))
    assert [e["gain"] for e in book.exchanges] == [None, 0, -1500] and book.realized == -15


def test_unknown_price_carries_the_cost_over():
    book = replay(_events(STORY[:7]))
    assert book.unpriced == 1 and book.realized == 0
    assert book.cost["ETH"] == Decimal("495") and book.fees == Decimal("14")
    assert book.exchanges[-1]["value"] is None and book.exchanges[-1]["gain"] is None


def test_sale_received_crypto_and_missing_start():
    rows = [("C1", "D1", "2026-12-02 08:00:00", "deposit", "", "SOL", "2", "0"),
            ("C2", "T1", "2026-12-03 08:00:00", "trade", "tradespot", "SOL", "-1", "0"),
            ("C3", "T1", "2026-12-03 08:00:00", "trade", "tradespot", "ZEUR", "120", "1.2"),
            ("C4", "W1", "2026-12-04 08:00:00", "withdrawal", "", "ZEUR", "-100", "0"),
            ("C5", "R1", "2026-12-05 08:00:00", "reward", "bonus", "ZEUR", "10", "0")]
    book = replay(_events(rows, C1="100"))
    assert (book.received, book.realized, book.paid_in, book.other) == (200, 20, -100, 10)
    assert book.fees == Decimal("1.2") and book.held["EUR"] == Decimal("28.8") and not book.short
    assert replay(_events(STORY[5:7], L06="60")).short == {"SOL"}


# --- page du placement -----------------------------------------------------------------------------------------------------

def _kraken_page(conn, entries, positions, deposits=(("2026-12-01", -100_000),)):
    category = savings_category_named(conn, "Kraken")
    account, wallet = _account(conn), _wallet(conn, category=category)
    for day, cents in deposits:
        _transfer(conn, account, day, cents, category)
    _read(conn, wallet, READ_AT, *positions)
    ledger.store(conn, wallet, entries)
    prices = {"L06": "60", "L07": "2000", "L08": "45000"}
    conn.executemany("UPDATE kraken_ledger SET price_eur = ? WHERE txid = ?", [(p, t) for t, p in prices.items()])
    return wallet


POSITIONS = (("token", "EUR", "91", 9_100), ("token", "BTC", "0.0059", 23_600), ("token", "ETH", "0.0485", 9_700),
             ("stake", "ETH", "0.1004", 20_080))


def test_parts_add_up_to_the_displayed_gain(conn):
    wallet = _kraken_page(conn, ledger.parse(_csv(STORY)), POSITIONS)
    detail = h.wallet_detail(conn, wallet, YEAR, TODAY)
    found = detail["history"]
    assert detail["place"]["gap"] == found["gap"] == 62_480 - 100_000 == sum(found["parts"].values())
    assert found["parts"] == {"fees": -1_700, "realized": -20_000, "sent_out": -10_000, "received": 0, "other": 0,
                              "in_transit": 0, "hidden": 0, "latent": -5_820}
    assert [(a["symbol"], a["cost"], a["gain"]) for a in found["assets"]] == [
        ("ETH", 29_700, 80), ("BTC", 29_500, -5_900), ("EUR", 9_100, 0)]
    assert sum(a["gain"] for a in found["assets"]) == found["parts"]["latent"]
    assert (found["first"], found["last"], found["count"]) == ("2026-12-01", "2026-12-20", 11)
    assert found["mismatch"] == [] and found["missing_start"] == [] and found["unpriced"] == 0
    assert found["moves"] == [{"date": "2026-12-12", "symbol": "BTC", "quantity": "-0.002", "value": -9_000}]
    assert [e["gain"] for e in found["exchanges"]] == [-20_000, None, None]


def test_transfer_not_seen_by_kraken_and_outdated_file_are_shown(conn):
    wallet = _kraken_page(conn, ledger.parse(_csv(STORY[:5])), POSITIONS, (("2026-12-01", -100_000), ("2026-12-22", -5_000)))
    found = h.wallet_detail(conn, wallet, YEAR, TODAY)["history"]
    assert found["parts"]["in_transit"] == -5_000 and sum(found["parts"].values()) == found["gap"]
    assert found["mismatch"] == ["ETH", "BTC", "SOL"]


def test_hidden_token_and_earlier_period(conn):
    wallet = _kraken_page(conn, ledger.parse(_csv(STORY)), POSITIONS)
    conn.execute("INSERT INTO hidden_mints(mint) VALUES ('BTC')")
    found = h.wallet_detail(conn, wallet, YEAR, TODAY)["history"]
    assert found["parts"]["hidden"] == -29_500 and found["parts"]["latent"] == 80
    before = h.wallet_detail(conn, wallet, Period(date(2026, 11, 1), date(2026, 11, 30)), TODAY)["history"]
    assert before["parts"] is None and before["count"] == 11           # aucun relevé à cette date
    ledger.clear(conn, wallet)
    assert h.wallet_detail(conn, wallet, YEAR, TODAY)["history"] is None


# --- cours passés ------------------------------------------------------------------------------------------------------------

def _runtime(tmp_path, fake):
    def run(fn):
        c = connect(tmp_path / "t.db")
        try:
            return fn(c)
        finally:
            c.close()
    pauses = []
    return KrakenRuntime(run, run, transport=fake, clock=lambda: NOW, pause=pauses.append), run


def _prices(run):
    return dict(run(lambda c: c.execute("SELECT txid, price_eur FROM kraken_ledger WHERE price_eur IS NOT NULL").fetchall()))


def test_prices_are_read_for_exchanges_and_transfers_only(tmp_path, conn):
    _wallet(conn)
    conn.commit()
    fake = FakeKraken().on("OHLC", {"XXBTZEUR": _candles([("2026-12-04", 50_000), ("2026-12-12", 45_000)]), "last": 1},
                           {"XETHZEUR": _candles([("2026-12-04", 2_000)]), "last": 1},
                           {"SOLEUR": _candles([("2026-12-04", 100), ("2026-12-10", 60)]), "last": 1})
    runtime, run = _runtime(tmp_path, fake)
    # ordre des lectures : ETH et SOL (échange), puis BTC (retrait)
    fake.routes["OHLC"] = [fake.routes["OHLC"][i] for i in (1, 2, 0)]
    assert runtime.import_history(_csv(STORY), 10**6) == {"rows": 11, "added": 11, "unpriced": 0}
    assert _prices(run) == {"L07": "2000", "L06": "60", "L08": "45000"}
    assert [c["query"] for c in fake.calls("OHLC")] == [{"pair": p, "interval": "60"} for p in ("XETHZEUR", "SOLEUR", "XXBTZEUR")]
    assert all(c["path"].startswith("/0/public/") and "API-Key" not in c["headers"] for c in fake.requests)
    runtime.import_history(_csv(STORY), 10**6)
    assert len(fake.calls("OHLC")) == 3                                # rien à relire


def test_old_operations_use_longer_candles_and_dollar_pairs(tmp_path, conn):
    _wallet(conn)
    conn.commit()
    day = [int(datetime(2026, 7, 1, tzinfo=timezone.utc).timestamp())]
    fake = FakeKraken().on("OHLC", {"DOTUSD": [[*day, "6", "6", "6", "6", "6", "1", 1]], "last": 1},
                           {"ZEURZUSD": [[*day, "1.2", "1.2", "1.2", "1.2", "0", "0", 0]], "last": 1})
    runtime, run = _runtime(tmp_path, fake)
    rows = [("L1", "D1", "2026-07-01 15:00:00", "deposit", "", "DOT", "10", "0")]
    assert runtime.import_history(_csv(rows), 10**6)["unpriced"] == 0
    assert _prices(run) == {"L1": "5"}
    assert {c["query"]["interval"] for c in fake.calls("OHLC")} == {"1440"}


def test_price_failure_keeps_the_history_and_is_retried(tmp_path, conn):
    _wallet(conn)
    conn.commit()
    fake = FakeKraken().error("OHLC", "EAPI:Rate limit exceeded")
    runtime, run = _runtime(tmp_path, fake)
    assert runtime.import_history(_csv(STORY), 10**6) == {"rows": 11, "added": 11, "unpriced": 3}
    fake.on("OHLC", {"X": _candles([("2026-12-04", 70)]), "last": 1})
    assert runtime.fill_prices(1) == 0 and set(_prices(run).values()) == {"70"}


# --- routes --------------------------------------------------------------------------------------------------------------------

def test_routes(tmp_path):
    fake = FakeKraken().on("Balance", {"ZEUR": "91", "XXBT": "0.0059", "XETH": "0.1489"})
    fake.on("OHLC", {"X": _candles([("2026-12-04", 60)]), "last": 1})
    app = create_app(Settings(data_dir=tmp_path, password_hash=hash_password(PASSWORD)), kraken_transport=fake,
                     start_mail_thread=False)
    app.state.kraken._pause, app.state.kraken._clock = (lambda s: None), (lambda: NOW)
    url = "/api/tabs/banque/kraken/history"

    def send(client, data, name="ledgers.csv"):
        return client.post(url, files={"file": (name, data)}, headers=H)
    with TestClient(app) as client:
        assert send(client, _csv(STORY)).status_code == 401
        client.post("/api/login", json={"password": PASSWORD}, headers=H)
        assert send(client, _csv(STORY)).status_code == 409            # aucun compte Kraken suivi
        client.put("/api/tabs/banque/kraken/key", json={"api_key": API_KEY, "api_secret": API_SECRET}, headers=H)
        refused = send(client, b"nom,prenom\n")
        assert refused.status_code == 422 and "Registres" in refused.json()["detail"]
        assert send(client, _csv(STORY)).json() == {"rows": 11, "added": 11, "unpriced": 0}
        [wallet] = client.get("/api/tabs/banque/wallets", headers=H).json()["wallets"]
        params = {"start": "2026-01-01", "end": "2026-12-31"}
        page = client.get(f"/api/tabs/epargne/place/{wallet['id']}", params=params, headers=H).json()
        parts = page["history"]["parts"]
        assert sum(Decimal(v) for v in parts.values()) == Decimal(page["history"]["gap"])
        assert parts["realized"] == "-200.00" and page["history"]["exchanges"][0]["sold"] == [{"symbol": "SOL", "quantity": "5"}]
        assert client.delete(url, headers=H).json() == {"deleted": 11}
        assert client.get(f"/api/tabs/epargne/place/{wallet['id']}", params=params, headers=H).json()["history"] is None


def test_ether_is_not_mistaken_for_the_old_eth2(tmp_path, conn):
    """Le catalogue réel de Kraken liste aussi ETH2, sans paire en euros, et avant XETH."""
    _wallet(conn)
    conn.commit()
    fake = FakeKraken().on("OHLC", {"X": _candles([("2026-12-04", 2_000)]), "last": 1})
    fake.on("Assets", {"ETH2": {"altname": "ETH2"}, "ETH2.S": {"altname": "ETH2.S"}, "XETH": {"altname": "ETH"}})
    runtime, run = _runtime(tmp_path, fake)
    rows = [("L1", "D1", "2026-12-10 15:00:00", "deposit", "", "XETH", "1", "0")]
    assert runtime.import_history(_csv(rows), 10**6)["unpriced"] == 0
    assert _prices(run) == {"L1": "2000"} and fake.calls("OHLC")[0]["query"]["pair"] == "XETHZEUR"
