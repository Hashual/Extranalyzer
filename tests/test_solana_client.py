import json

import pytest

from app.sources.enablebanking.client import EnableBankingError, ResponseTooLarge
from app.sources.solana.client import HeliusClient, HeliusError, RateLimited
from tests.fakehelius import FakeHelius

KEY = "cle-secrete-fictive"
OWNER = "ProprietaireFictif1111111111111111111111111"


def client(fake) -> HeliusClient:
    return HeliusClient(KEY, transport=fake)


def page(n: int, start: int = 0, **extra) -> dict:
    return {"total": n, "limit": 1000, "page": 1, "items": [{"id": f"mint{start + i}"} for i in range(n)], **extra}


def test_assets_paginates():
    fake = FakeHelius().on("getAssetsByOwner", page(1000), page(3, 1000))
    items, _ = client(fake).assets_by_owner(OWNER)
    assert len(items) == 1003
    calls = fake.calls("getAssetsByOwner")
    assert [c["params"]["page"] for c in calls] == [1, 2]
    assert calls[0]["params"]["ownerAddress"] == OWNER and calls[0]["params"]["limit"] == 1000
    assert calls[0]["params"]["displayOptions"] == {"showFungible": True, "showNativeBalance": True}
    assert calls[0]["http_method"] == "POST" and calls[0]["query"] == {"api-key": KEY}


def test_assets_native_balance():
    native = {"lamports": 5_000_000_000, "price_per_sol": 100.0, "total_price": 500.0}
    fake = FakeHelius().on("getAssetsByOwner", page(2, nativeBalance=native))
    items, balance = client(fake).assets_by_owner(OWNER)
    assert len(items) == 2 and balance == native


def test_assets_without_native_balance():
    _, balance = client(FakeHelius().on("getAssetsByOwner", page(1))).assets_by_owner(OWNER)
    assert balance is None


def test_asset():
    fake = FakeHelius().on("getAsset", {"id": "mintX", "content": {}})
    assert client(fake).asset("mintX")["id"] == "mintX"
    assert fake.calls("getAsset")[0]["params"]["id"] == "mintX"


def test_epoch():
    assert client(FakeHelius().on("getEpochInfo", {"epoch": 812, "slotIndex": 3})).epoch() == 812


def test_stake_accounts_dedup():
    a, b = {"pubkey": "stakeA", "account": {}}, {"pubkey": "stakeB", "account": {}}
    fake = FakeHelius().on("getProgramAccounts", [a, b], [b])
    found = client(fake).stake_accounts(OWNER)
    assert [s["pubkey"] for s in found] == ["stakeA", "stakeB"]
    calls = fake.calls("getProgramAccounts")
    assert len(calls) == 2
    assert [c["params"][0] for c in calls] == ["Stake11111111111111111111111111111111111111"] * 2
    for call, offset in zip(calls, (12, 44)):
        options = call["params"][1]
        assert options["encoding"] == "jsonParsed"
        assert options["filters"] == [{"memcmp": {"offset": offset, "bytes": OWNER}}]


def error_cases():
    def network(*_):
        raise EnableBankingError(0, "NETWORK", f"Enable Banking injoignable {KEY}")

    return [
        (lambda: FakeHelius().on("getEpochInfo", (429, {"error": {"message": f"too many {KEY}?api-key={KEY}"}})),
         RateLimited),
        (lambda: FakeHelius().on("getEpochInfo", (200, {"error": {"code": -32602, "message": f"x api-key {KEY}"}})),
         HeliusError),
        (lambda: FakeHelius().on("getEpochInfo", (500, {"message": f"boom {KEY}"})), HeliusError),
        (lambda: network, HeliusError),
    ]


def test_rate_limited():
    fake = FakeHelius().on("getEpochInfo", (429, {}))
    with pytest.raises(RateLimited) as exc:
        client(fake).epoch()
    assert exc.value.status == 429


def test_rpc_error():
    fake = FakeHelius().on("getEpochInfo", (200, {"error": {"code": -32602, "message": "x"}}))
    with pytest.raises(HeliusError) as exc:
        client(fake).epoch()
    assert not isinstance(exc.value, RateLimited) and exc.value.message


def test_http_error_message_truncated():
    fake = FakeHelius().on("getEpochInfo", (500, {"error": {"message": "y" * 500}}))
    with pytest.raises(HeliusError) as exc:
        client(fake).epoch()
    assert len(exc.value.message) <= 200


def test_network_error():
    def transport(*_):
        raise EnableBankingError(0, "NETWORK", "Enable Banking injoignable (URLError)")

    with pytest.raises(HeliusError) as exc:
        HeliusClient(KEY, transport=transport).epoch()
    assert exc.value.code == "NETWORK" and exc.value.status == 0
    assert exc.value.message == "Helius injoignable" and "Enable Banking" not in str(exc.value)


@pytest.mark.parametrize("make,expected", error_cases())
def test_errors_never_leak_key(make, expected):
    with pytest.raises(expected) as exc:
        HeliusClient(KEY, transport=make()).epoch()
    assert KEY not in str(exc.value) and "api-key" not in str(exc.value)
    assert KEY not in exc.value.message and "api-key" not in exc.value.message


def test_assets_truncated_after_max_pages():
    fake = FakeHelius().on("getAssetsByOwner", *[page(1000, n * 1000) for n in range(50)])
    with pytest.raises(HeliusError) as exc:
        client(fake).assets_by_owner(OWNER)
    assert exc.value.code == "TRUNCATED" and "incomplète" in exc.value.message
    assert KEY not in str(exc.value)


def test_assets_filtered_page_by_page():
    """Des milliers de NFT de spam ne s'accumulent pas en mémoire ; la pagination compte pourtant les pages entières."""
    def spam(start):
        return {"items": [{"id": f"nft{start + i}", "interface": "V1_NFT"} for i in range(1000)]}
    tokens = {"items": [{"id": f"jeton{i}", "interface": "FungibleToken"} for i in range(2)]}
    fake = FakeHelius().on("getAssetsByOwner", spam(0), spam(1000), spam(2000), tokens)
    items, _ = client(fake).assets_by_owner(OWNER, keep=lambda i: i.get("interface") == "FungibleToken")
    assert [i["id"] for i in items] == ["jeton0", "jeton1"]
    assert [c["params"]["page"] for c in fake.calls("getAssetsByOwner")] == [1, 2, 3, 4]


def _limited_helius(total: int, largest_page: int):
    """Faux Helius à `total` actifs, dont une page de plus de `largest_page` actifs dépasse la taille acceptée."""
    fake, limits = FakeHelius(), []

    def transport(method, url, headers, body):
        params = json.loads(body)["params"]
        number, limit = params["page"], params["limit"]
        limits.append((number, limit))
        count = max(0, min(limit, total - (number - 1) * limit))
        if count > largest_page:
            raise ResponseTooLarge(0, "NETWORK", f"Enable Banking injoignable (réponse trop volumineuse) {KEY}")
        return fake.on("getAssetsByOwner", page(count, (number - 1) * limit, nativeBalance={"lamports": number}))(
            method, url, headers, body)
    return transport, limits


def test_assets_too_large_pages_are_read_again_in_smaller_ones():
    """Quelques centaines de NFT de spam aux métadonnées énormes ne rendent pas le portefeuille illisible."""
    transport, limits = _limited_helius(total=1100, largest_page=300)
    items, native = HeliusClient(KEY, transport=transport).assets_by_owner(OWNER)
    assert [i["id"] for i in items] == [f"mint{n}" for n in range(1100)]        # ni manque ni doublon
    assert native == {"lamports": 1}
    assert limits == [(1, 1000), (1, 250), (2, 250), (3, 250), (4, 250), (5, 250)]


def test_assets_always_too_large_is_an_explicit_error():
    transport, limits = _limited_helius(total=1100, largest_page=0)
    with pytest.raises(HeliusError) as exc:
        HeliusClient(KEY, transport=transport).assets_by_owner(OWNER)
    assert (exc.value.code, exc.value.message) == ("TOO_LARGE", "réponse de Helius trop volumineuse")
    assert [limit for _, limit in limits] == [1000, 250, 50] and KEY not in str(exc.value)
