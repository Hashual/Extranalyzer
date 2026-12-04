import io
import json

from app.sources.traderepublic.probe import describe_shape, main
from tests.faketr import PHONE, PIN, PROCESS_ID, FakeConnector, FakeTR, FakeWs, make_jwt

ISIN = "FR0000999999"
PEA_NO, CTO_NO = "9876543210", "1234567890"
AMOUNT, AVG = "4321.99", "87.65"
JWT = make_jwt({"sub": "utilisateur-fictif", "claims": {"default": {"secAccNo": CTO_NO},
                                                       "tax_wrapper_fr": {"secAccNo": PEA_NO}}})


def test_describe_shape_never_prints_values():
    shape = describe_shape({"isin": "FR0000000000", "netSize": "12.5", "items": [{"a": 1}, {"a": 2}]})
    assert "isin: str" in shape and "netSize: str" in shape and "items: list[2]" in shape
    assert "FR0000000000" not in shape and "12.5" not in shape


def test_describe_shape_masks_identifier_like_keys_and_scalars():
    shape = describe_shape({"1234567890": {"x": 1.5, "y": True, "z": None}, "FR0000000000": "valeur", "nom": 7})
    assert "1234567890" not in shape and "FR0000000000" not in shape and "valeur" not in shape
    assert shape.count("<id>") == 2
    assert "x: float" in shape and "y: bool" in shape and "z: null" in shape and "nom: int" in shape
    assert "dict[1]" in describe_shape({"a": {"b": {"c": 1}}}, depth=1)


def _ws_handler(text: str) -> list[str]:
    if not text.startswith("sub "):
        return []
    _, sub_id, raw = text.split(" ", 2)
    payload = json.loads(raw)
    kind = payload["type"]
    if kind == "compactPortfolioByType":
        body = {"positions": [{"instrumentId": ISIN, "netSize": AMOUNT, "averageBuyIn": AVG}]}
    elif kind == "instrument":
        body = {"name": "Nom fictif", "exchangeIds": ["XYZ"]}
    elif kind == "ticker":
        if payload["id"].endswith(".LSX"):
            return [f'{sub_id} E {{"errors": [{{"errorCode": "FORBIDDEN"}}]}}']
        body = {"last": {"price": AMOUNT}}
    elif kind == "availableCash":
        body = {"amount": AMOUNT, "currencyId": "EUR"}
    elif kind == "accountPairs":
        body = {"accounts": [{"accountNumber": PEA_NO}]}
    else:
        return [f'{sub_id} E {{"errors": [{{"errorCode": "BAD_SUBSCRIPTION"}}]}}']
    return [f"{sub_id} A {json.dumps(body)}"]


def test_probe_runs_end_to_end_on_fakes():
    fake = (FakeTR()
            .on("POST", "/api/v2/auth/web/login", (200, {"processId": PROCESS_ID}))
            .on("GET", "/processes/" + PROCESS_ID,
                (200, {"status": "PENDING"}),
                (200, {"status": "COMPLETED"},
                 [f"tr_session={JWT}; Path=/; Max-Age=300", "tr_refresh=secretrefresh; Path=/; Expires=Wed, 01 Jan 2031 00:00:00 GMT"]))
            .on("GET", "/api/v1/auth/web/session", (200, {}, [f"tr_session={JWT}; Path=/; Max-Age=300"]))
            .on("GET", "/api/v2/auth/account", (200, {"email": "perso@exemple.fr", "accounts": [{"iban": "FR7600000000"}]})))
    ws = FakeWs(["connected"], on_send=_ws_handler)
    out, sleeps = io.StringIO(), []
    code = main([], input_fn=lambda prompt="": PHONE, getpass_fn=lambda prompt="": PIN, http=fake,
                connector=FakeConnector(ws), out=out, sleep=sleeps.append)
    text = out.getvalue()
    assert code == 0 and sleeps == [2]
    for secret in (PHONE, PIN, JWT, "secretrefresh", ISIN, PEA_NO, CTO_NO, AMOUNT, AVG, "perso@exemple.fr", "FR7600000000",
                   "utilisateur-fictif"):
        assert secret not in text
    assert "Confirmez" in text and "tr_session" in text and "Max-Age=300" in text and "tr_refresh" in text
    assert "COMPLETED" in text and "tax_wrapper_fr" in text and "default" in text
    assert "positions: list[1]" in text and "FORBIDDEN" in text
    sent = [json.loads(s.split(" ", 2)[2])["type"] for s in ws.sent if s.startswith("sub ")]
    assert "compactPortfolioByType" in sent and "instrument" in sent and "availableCash" in sent
    assert sent.count("ticker") == 2     # place préférée refusée, puis première place de l'instrument


def test_probe_isolates_step_failures_and_never_prints_error_content():
    fake = (FakeTR()
            .on("POST", "/api/v2/auth/web/login", (200, {"processId": PROCESS_ID}))
            .on("GET", "/processes/" + PROCESS_ID, (200, {"status": "CONFIRMED"}, [f"tr_session={JWT}"]))
            .on("GET", "/api/v1/auth/web/session", (401, {})))
    out = io.StringIO()
    code = main([], input_fn=lambda prompt="": PHONE, getpass_fn=lambda prompt="": PIN, http=fake,
                connector=FakeConnector(FakeWs()), out=out, sleep=lambda s: None)
    text = out.getvalue()
    assert code == 0
    assert "SessionExpired" in text and "401" in text      # le renouvellement échoue, la sonde continue
    assert PHONE not in text and PIN not in text and JWT not in text


def test_probe_stops_when_login_is_rejected():
    fake = FakeTR().on("POST", "/api/v2/auth/web/login", (401, {"errors": [{"errorCode": "BAD_CREDENTIALS"}]}))
    out = io.StringIO()
    code = main([], input_fn=lambda prompt="": PHONE, getpass_fn=lambda prompt="": PIN, http=fake,
                connector=FakeConnector(FakeWs()), out=out, sleep=lambda s: None)
    assert code == 1 and "BAD_CREDENTIALS" in out.getvalue() and PIN not in out.getvalue()


def test_probe_masks_free_text_error_codes_and_short_numeric_keys():
    fake = FakeTR().on("POST", "/api/v2/auth/web/login", (401, {"error": "mot de passe hunter2 refusé"}))
    out = io.StringIO()
    code = main([], input_fn=lambda prompt="": PHONE, getpass_fn=lambda prompt="": PIN, http=fake,
                connector=FakeConnector(FakeWs()), out=out, sleep=lambda s: None)
    assert code == 1 and "hunter2" not in out.getvalue() and "<code>" in out.getvalue()
    assert "<id>" in describe_shape({"1234": 1}) and "1234" not in describe_shape({"1234": 1})


def test_probe_reads_real_shaped_answers_without_printing_values():
    pea, cto, pea_cash, cto_cash = "1111222233", "4444555566", "7777888899", "5555666677"
    jwt = make_jwt({"act": {"acc": {"owner": {"default": {"sec": [cto], "cash": [cto_cash]},
                                             "tax_wrapper_fr": {"sec": [pea], "cash": [pea_cash]}}}},
                    "iat": 1000, "exp": 1000 + 7200})

    def handler(text):
        if not text.startswith("sub "):
            return []
        _, sub_id, raw = text.split(" ", 2)
        payload = json.loads(raw)
        kind = payload["type"]
        if kind == "accountPairs":
            body = {"accounts": [{"productType": "PEA", "accountAccessType": "owner", "status": "ACTIVE",
                                  "securitiesAccountNumber": pea}]}
        elif kind == "compactPortfolioByType":
            body = {"categories": [{"categoryType": "stock", "positions": [
                {"instrumentId": ISIN, "netSize": AMOUNT, "averageBuyIn": AVG, "nested": {"deep": {"x": 1}}},
                {"instrumentId": "FR0000888888"}, {"instrumentId": "FR0000777777"}]}]}
        elif kind == "instrument":
            body = {"name": "Nom fictif", "exchanges": [{"slug": "XET"}]}
        elif kind == "ticker":
            if payload["id"].endswith(".LSX"):
                return [f'{sub_id} E {{"errors": [{{"errorCode": "FORBIDDEN"}}]}}']
            body = {"last": {"price": AMOUNT}}
        elif kind == "availableCash":
            body = [{"accountNumber": pea_cash, "currencyId": "EUR", "amount": 4321.99}]
        else:
            return []
        return [f"{sub_id} A {json.dumps(body)}"]

    fake = (FakeTR()
            .on("POST", "/api/v2/auth/web/login", (200, {"processId": PROCESS_ID}))
            .on("GET", "/processes/" + PROCESS_ID, (200, {"status": "COMPLETED"}, [f"tr_session={jwt}"]))
            .on("GET", "/api/v1/auth/web/session", (200, {}, [f"tr_session={jwt}"])))
    out = io.StringIO()
    main([], input_fn=lambda prompt="": PHONE, getpass_fn=lambda prompt="": PIN, http=fake,
         connector=FakeConnector(FakeWs(["connected"], on_send=handler)), out=out, sleep=lambda s: None)
    text = out.getvalue()
    for secret in (jwt, ISIN, "FR0000888888", pea, cto, pea_cash, cto_cash, AMOUNT, AVG, "4321.99", "owner\"", "=owner"):
        assert secret not in text
    assert "Durée de la session : 7200 s (2.00 h)" in text and "Durée de la session après renouvellement : 7200 s" in text
    assert "catégories (tax_wrapper_fr) : 1 ; types : stock" in text and "positions (tax_wrapper_fr) : 3" in text
    assert "forme de la première position (tax_wrapper_fr) : {instrumentId: str, netSize: str, averageBuyIn: str, " \
           "nested: {deep: {x: int}}}" in text
    assert "place qui répond : XET" in text
    assert "productType=PEA accountAccessType=<valeur> status=ACTIVE ; numéro = PEA : True ; numéro = CTO : False" in text
    assert text.count("compte espèces PEA : True ; compte espèces CTO : False") == 2
