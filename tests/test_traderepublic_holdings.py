import copy
import json
import logging
from decimal import Decimal
from pathlib import Path

import pytest

from app.sources.traderepublic.client import Session, Stream, TRError
from app.sources.traderepublic.holdings import read_all, read_wrapper, securities_accounts
from tests.faketr import FakeWs, make_jwt

FIXTURES = Path(__file__).parent / "fixtures" / "traderepublic"
PEA_NO, CTO_NO = "0000000021", "0000000011"     # numéros fictifs de claims.json
FONDS, ACTION, TRACKER = "ZZFICTIF0001", "ZZFICTIF0002", "ZZFICTIF0003"
SILENT = object()                               # aucune réponse : l'attente expire
BROKEN = object()                               # flux coupé à l'envoi de l'abonnement
HUGE = "1e999999999"


def fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def ticker(price: str) -> dict:
    answer = fixture("ticker.json")
    answer["last"]["price"] = price
    return answer


class Refused:
    """Trame `E` renvoyée par Trade Republic."""

    def __init__(self, code: str = "FORBIDDEN"):
        self.code = code


def fake_stream(script: dict) -> tuple[Stream, FakeWs, list[tuple[str, str | None]]]:
    """Flux fictif : `script[(type, id ou secAccNo)]` = réponse, `Refused()`, `SILENT` (défaut) ou `BROKEN`."""
    asked: list[tuple[str, str | None]] = []

    def on_send(text: str) -> list[str]:
        if not text.startswith("sub "):
            return []
        _, sub_id, body = text.split(" ", 2)
        payload = json.loads(body)
        key = (payload["type"], payload.get("id") or payload.get("secAccNo"))
        asked.append(key)
        answer = script.get(key, SILENT)
        if answer is BROKEN:
            raise TRError(0, "NETWORK", "Trade Republic injoignable")
        if answer is SILENT:
            return []
        if isinstance(answer, Refused):
            return [f'{sub_id} E {json.dumps({"errors": [{"errorCode": answer.code}]})}']
        return [f"{sub_id} A {json.dumps(answer)}"]

    ws = FakeWs(on_send=on_send)
    return Stream(ws), ws, asked


def pea_script() -> dict:
    return {("compactPortfolioByType", PEA_NO): fixture("portfolio_pea.json"),
            ("ticker", f"{FONDS}.LSX"): ticker("100.004"),
            ("ticker", f"{ACTION}.LSX"): ticker("10.255")}


def test_securities_accounts_maps_wrappers():
    session = Session({"tr_session": make_jwt(fixture("claims.json"))})
    assert securities_accounts(session) == {"pea": PEA_NO, "cto": CTO_NO}


def test_only_cto_when_no_pea_wrapper():
    claims = fixture("claims.json")
    del claims["act"]["acc"]["owner"]["tax_wrapper_fr"]
    assert securities_accounts(Session({"tr_session": make_jwt(claims)})) == {"cto": CTO_NO}
    claims["act"]["acc"]["owner"]["default"]["sec"] = []
    assert securities_accounts(Session({"tr_session": make_jwt(claims)})) == {}
    assert securities_accounts(Session({})) == {}


def test_read_wrapper_values_positions_with_ticker():
    stream, _, _ = fake_stream(pea_script())
    reading = read_wrapper(stream, PEA_NO)
    by_isin = {p.mint: p for p in reading.positions}
    assert set(by_isin) == {FONDS, ACTION}
    fonds, action = by_isin[FONDS], by_isin[ACTION]
    assert (fonds.kind, fonds.name, fonds.symbol, fonds.amount) == ("security", "Fonds Fictif Monde",
                                                                      "Fonds Fictif Monde", Decimal("12.5"))
    assert fonds.price_eur == Decimal("100.004") and fonds.value_eur_cents == 125005      # 1250,05 €
    assert action.price_eur == Decimal("10.255") and action.value_eur_cents == 3077       # 30,765 € arrondi au-dessus
    assert {p.price_source for p in reading.positions} == {"traderepublic"}
    assert reading.total_eur_cents == 128082
    assert reading.unpriced_count == 0


@pytest.mark.parametrize("failure", [Refused("FORBIDDEN"), SILENT])
def test_missing_ticker_falls_back_to_buy_in(failure):
    stream, _, _ = fake_stream(pea_script() | {("ticker", f"{ACTION}.LSX"): failure})
    reading = read_wrapper(stream, PEA_NO)
    action = next(p for p in reading.positions if p.mint == ACTION)
    assert action.price_source == "buy_in"
    assert action.price_eur == Decimal("41.50")
    assert action.value_eur_cents == 12450                                               # 41,50 € × 3
    assert reading.total_eur_cents == 125005 + 12450
    assert reading.unpriced_count == 1


@pytest.mark.parametrize("failure", [Refused("FORBIDDEN"), SILENT])
def test_lsx_only_and_failure_never_requests_instrument(failure):
    stream, ws, asked = fake_stream(pea_script() | {("ticker", f"{ACTION}.LSX"): failure})
    reading = read_wrapper(stream, PEA_NO)
    assert asked == [("compactPortfolioByType", PEA_NO), ("ticker", f"{FONDS}.LSX"), ("ticker", f"{ACTION}.LSX")]
    assert not any('"instrument"' in text for text in ws.sent)
    assert [p.price_source for p in reading.positions] == ["traderepublic", "buy_in"]


def test_timeout_stops_ticker_requests_for_the_rest_of_the_reading():
    session = Session({"tr_session": make_jwt(fixture("claims.json"))})
    script = pea_script() | {("ticker", f"{FONDS}.LSX"): SILENT,
                             ("compactPortfolioByType", CTO_NO): fixture("portfolio_cto.json"),
                             ("ticker", f"{TRACKER}.LSX"): ticker("60.00")}
    stream, _, asked = fake_stream(script)
    readings = read_all(session, stream)
    assert [k for k in asked if k[0] == "ticker"] == [("ticker", f"{FONDS}.LSX")]
    assert readings["pea"].unpriced_count == 2 and readings["cto"].unpriced_count == 2
    assert readings["pea"].total_eur_cents == 100154 + 12450                         # 80,1234 × 12,5 et 41,50 × 3

    stream, _, asked = fake_stream(pea_script() | {("ticker", f"{FONDS}.LSX"): Refused("FORBIDDEN")})
    reading = read_wrapper(stream, PEA_NO)                                            # un refus n'arrête rien
    assert ("ticker", f"{ACTION}.LSX") in asked
    assert reading.unpriced_count == 1


@pytest.mark.parametrize("last", [None, {"time": 1, "size": 1}, {"price": "0"}, {"price": "abc"}, {"price": HUGE}])
def test_unusable_last_price_falls_back_to_buy_in(last):
    answer = fixture("ticker.json")
    if last is None:
        del answer["last"]
    else:
        answer["last"] = last
    stream, _, _ = fake_stream(pea_script() | {("ticker", f"{ACTION}.LSX"): answer})
    reading = read_wrapper(stream, PEA_NO)
    action = next(p for p in reading.positions if p.mint == ACTION)
    assert (action.price_source, action.value_eur_cents) == ("buy_in", 12450)
    assert reading.unpriced_count == 1


def test_network_error_fails_the_reading():
    stream, _, _ = fake_stream(pea_script() | {("ticker", f"{ACTION}.LSX"): BROKEN})
    with pytest.raises(TRError) as err:
        read_wrapper(stream, PEA_NO)
    assert err.value.code == "NETWORK"


@pytest.mark.parametrize("field, value, lsx", [("netSize", "1e30", True), ("netSize", HUGE, True),
                                               ("averageBuyIn", HUGE, False)])
def test_oversized_numbers_skip_the_position(caplog, field, value, lsx):
    portfolio = fixture("portfolio_pea.json")
    portfolio["categories"][0]["positions"][1][field] = value
    script = pea_script() | {("compactPortfolioByType", PEA_NO): portfolio}
    if not lsx:
        script[("ticker", f"{ACTION}.LSX")] = Refused("FORBIDDEN")
    stream, _, _ = fake_stream(script)
    with caplog.at_level(logging.WARNING, logger="app.sources.traderepublic.holdings"):
        reading = read_wrapper(stream, PEA_NO)
    assert [p.mint for p in reading.positions] == [FONDS]
    assert reading.total_eur_cents == 125005
    assert "1 position(s) ignorée(s)" in caplog.text


def test_value_beyond_sqlite_integer_skips_the_position(caplog):
    """Cours et quantité acceptés un à un (< 10^12), mais leur produit en centimes dépasserait l'entier SQLite."""
    portfolio = fixture("portfolio_pea.json")
    portfolio["categories"][0]["positions"][1] |= {"netSize": "99999999999", "averageBuyIn": "99999999999"}
    script = pea_script() | {("compactPortfolioByType", PEA_NO): portfolio,
                             ("ticker", f"{ACTION}.LSX"): ticker("99999999999")}
    stream, _, _ = fake_stream(script)
    with caplog.at_level(logging.WARNING, logger="app.sources.traderepublic.holdings"):
        reading = read_wrapper(stream, PEA_NO)
    assert [p.mint for p in reading.positions] == [FONDS]
    assert reading.total_eur_cents == 125005
    assert "1 position(s) ignorée(s)" in caplog.text


def test_no_cash_position_and_no_available_cash_request():
    session = Session({"tr_session": make_jwt(fixture("claims.json"))})
    stream, ws, asked = fake_stream(pea_script() | {("compactPortfolioByType", CTO_NO): fixture("portfolio_cto.json"),
                                                    ("ticker", f"{TRACKER}.LSX"): ticker("60.00")})
    readings = read_all(session, stream)
    assert set(readings) == {"pea", "cto"}
    assert all(p.kind == "security" for r in readings.values() for p in r.positions)
    assert {p.mint for p in readings["cto"].positions} == {TRACKER, FONDS}
    assert readings["cto"].total_eur_cents == 4386 + 20001          # 0,731 × 60 € et 2 × 100,004 €
    assert not any("availableCash" in text for text in ws.sent)
    assert all(text.split(" ", 1)[0] in ("sub", "unsub") for text in ws.sent)        # lecture seule
    assert asked.count(("ticker", f"{FONDS}.LSX")) == 1                                # un seul cours par ISIN


def test_malformed_positions_are_skipped(caplog):
    portfolio = fixture("portfolio_pea.json")
    good = portfolio["categories"][0]["positions"]
    no_isin = {k: v for k, v in good[0].items() if k != "isin"}
    bad_size = copy.deepcopy(good[1]) | {"isin": TRACKER, "netSize": "beaucoup"}
    portfolio["categories"][0]["positions"] = [no_isin, good[0], bad_size, "pas-une-position", good[1]]
    portfolio["categories"].append({"categoryType": "stocksAndETFs", "positions": None})
    stream, _, _ = fake_stream(pea_script() | {("compactPortfolioByType", PEA_NO): portfolio})
    with caplog.at_level(logging.WARNING, logger="app.sources.traderepublic.holdings"):
        reading = read_wrapper(stream, PEA_NO)
    assert [p.mint for p in reading.positions] == [FONDS, ACTION]
    assert reading.total_eur_cents == 128082
    assert "3 position(s) ignorée(s)" in caplog.text
    for secret in (FONDS, ACTION, TRACKER, PEA_NO, "12.5", "beaucoup"):
        assert secret not in caplog.text


def test_portfolio_error_frame_fails_the_reading():
    stream, _, _ = fake_stream({("compactPortfolioByType", PEA_NO): Refused("FORBIDDEN")})
    with pytest.raises(TRError):
        read_wrapper(stream, PEA_NO)


@pytest.mark.parametrize("answer", [[], {"positions": "non"}, {"categories": "non"}])
def test_unexpected_portfolio_shape_fails_the_reading(answer):
    stream, _, _ = fake_stream({("compactPortfolioByType", PEA_NO): answer})
    with pytest.raises(TRError) as err:
        read_wrapper(stream, PEA_NO)
    assert err.value.code == "INVALID_JSON"


def test_broken_emoji_in_a_position_name_is_storable():
    """Un nom coupé au milieu d'un emoji ferait échouer l'enregistrement du relevé, sans message."""
    script = pea_script()
    script[("compactPortfolioByType", PEA_NO)]["categories"][0]["positions"][0]["name"] = "Fonds " + chr(0xD83D)
    stream, _, _ = fake_stream(script)
    assert "Fonds ?" in {p.name for p in read_wrapper(stream, PEA_NO).positions}
