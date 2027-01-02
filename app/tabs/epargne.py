"""Onglet « Épargne » : versements, retraits et solde net par destination, et cumul mensuel.

Convention de signe, nature et périmètre : ceux de `app.analytics.totals` (SIGNED_AMOUNT, EFFECTIVE_KIND,
scope_clause) ; jambes miroir exclues. Les virements internes appariés encore non classés forment une
destination sans id.
"""
import re
import sqlite3
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.analytics import holdings
from app.analytics.periods import month_keys
from app.analytics.totals import ANALYSIS_FROM, EFFECTIVE_KIND, INTERNAL_TRANSFERS, SIGNED_AMOUNT, scope_clause
from app.deps import get_conn
from app.importer.amounts import from_cents, to_cents
from app.tabs._params import Scope, scope
from app.tabs.registry import Tab
from app.web_json import to_jsonable

SIGNED = SIGNED_AMOUNT["savings"]
IS_SAVINGS = f"({EFFECTIVE_KIND}) = 'savings'"

router = APIRouter()


def _flows(deposits: int, withdrawals: int) -> dict:
    return {"deposits": from_cents(deposits), "withdrawals": from_cents(withdrawals),
            "net": from_cents(deposits - withdrawals)}


@router.get("/summary")
def summary(conn: Annotated[sqlite3.Connection, Depends(get_conn)], s: Annotated[Scope, Depends(scope)]):
    where, params = scope_clause(s.period, s.account_ids)
    flows = {cid: (dep, wd) for cid, dep, wd in conn.execute(
        f"""SELECT t.category_id,
                   COALESCE(SUM(CASE WHEN {SIGNED} > 0 THEN {SIGNED} END), 0),
                   COALESCE(SUM(CASE WHEN {SIGNED} < 0 THEN -({SIGNED}) END), 0)
            {ANALYSIS_FROM}
            WHERE {where} AND {IS_SAVINGS} GROUP BY 1""", params)}
    # Destinations : sous-catégories des racines « épargne », plus une racine si des opérations y sont
    # classées directement.
    categories = conn.execute(
        """SELECT c.id, c.name, p.name FROM categories c LEFT JOIN categories p ON p.id = c.parent_id
           WHERE c.kind = 'savings' ORDER BY c.parent_id IS NOT NULL, c.name""").fetchall()
    destinations = []
    for cid, name, parent_name in categories:
        if parent_name is None and cid not in flows:
            continue
        label = name if parent_name is not None else f"{name} (sans destination)"
        destinations.append({"id": cid, "name": label, **_flows(*flows.get(cid, (0, 0)))})
    if None in flows:
        destinations.append({"id": None, "name": INTERNAL_TRANSFERS, **_flows(*flows[None])})
    destinations.sort(key=lambda d: (-d["net"], d["name"]))

    per_month = dict(conn.execute(
        f"""SELECT substr(t.budget_date, 1, 7), SUM({SIGNED})
            {ANALYSIS_FROM}
            WHERE {where} AND {IS_SAVINGS} GROUP BY 1""", params).fetchall())
    monthly, cumulative = [], 0
    for month in month_keys(s.period):
        cumulative += per_month.get(month, 0)
        monthly.append({"month": month, "net": from_cents(per_month.get(month, 0)),
                        "net_cumulative": from_cents(cumulative)})

    total_dep = sum(dep for dep, _ in flows.values())
    total_wd = sum(wd for _, wd in flows.values())
    return to_jsonable({"destinations": destinations, "total": _flows(total_dep, total_wd), "monthly": monthly})


# Champs en centimes du tableau de bord ; les compteurs (count, unknown_count, ...) restent des entiers.
_CENTS = {"value", "change", "deposited", "gap", "compared_value", "savings", "crypto", "market", "deposited_period",
          "market_change", "amount", "paid_in", "fees", "realized", "sent_out", "received", "other", "in_transit", "hidden",
          "latent", "cost", "gain"}


def _euros(node, key=None):
    if isinstance(node, dict):
        return {k: _euros(v, k) for k, v in node.items()}
    if isinstance(node, list):
        return [_euros(v, key) for v in node]
    return from_cents(node) if key in _CENTS and isinstance(node, int) and not isinstance(node, bool) else node


def _today() -> date:
    return date.today()


@router.get("/dashboard")
def dashboard(conn: Annotated[sqlite3.Connection, Depends(get_conn)], s: Annotated[Scope, Depends(scope)]):
    """Avoirs de tous les comptes d'épargne et portefeuilles ; le sélecteur de comptes est ignoré."""
    return to_jsonable(_euros(holdings.dashboard(conn, s.period, _today())))


@router.get("/place/{wallet_id}")
def place(wallet_id: int, conn: Annotated[sqlite3.Connection, Depends(get_conn)], s: Annotated[Scope, Depends(scope)]):
    """Page d'un portefeuille ou d'un compte boursier : valeur et net versé jour par jour, versements."""
    detail = holdings.wallet_detail(conn, wallet_id, s.period, _today())
    if detail is None:
        raise HTTPException(404, "placement introuvable")
    return to_jsonable(_euros(detail))


class BalanceBody(BaseModel):
    amount: str                     # euros, ex. "12345.67" ou "12 345,67"
    day: date | None = None         # par défaut : aujourd'hui


def _savings_account(conn: sqlite3.Connection, account_id: int) -> None:
    if conn.execute("SELECT 1 FROM accounts WHERE id = ? AND kind = 'savings'", (account_id,)).fetchone() is None:
        raise HTTPException(404, "compte d'épargne introuvable")


# Montant sans espaces ni « € » : le point ne sépare les milliers que si une virgule suit ; deux décimales au plus.
_AMOUNT = re.compile(r"(?=.*\d)(?:\d{1,3}(?:\.\d{3})+(?=,)|\d*)(?:[.,]\d{0,2})?", re.ASCII)
_AMBIGUOUS = re.compile(r"\d{1,3}(?:\.\d{3})+", re.ASCII)


def _amount_cents(raw: str, what: str = "montant", maximum: int = 100_000_000) -> int:
    """Montant en euros saisi à la française (« 12345,67 », « 12 345,67 », « 12.345,67 » ou « 12345.67 ») -> centimes ;
    `maximum` en euros. L'onglet Budget l'utilise aussi : une même saisie a le même sens partout.

    Un point suivi d'exactement trois chiffres sans virgule (« 1.234 ») est ambigu : refusé."""
    text = re.sub(r"[\s€]", "", raw)                                # \s : espaces insécables comprises
    if _AMBIGUOUS.fullmatch(text):
        raise HTTPException(422, f"{what} invalide : « {text} » est ambigu, utilisez une virgule pour les centimes "
                                 "(ex. 1234,00)")
    if not _AMOUNT.fullmatch(text):
        raise HTTPException(422, f"{what} invalide : saisissez un nombre positif, au centime près (ex. 12345,67)")
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    value = Decimal(text)
    if value > maximum:
        raise HTTPException(422, f"{what} invalide : {maximum} € au plus")
    return to_cents(value)


@router.put("/balance/{account_id}")
def set_balance(account_id: int, body: BalanceBody, conn: Annotated[sqlite3.Connection, Depends(get_conn)]):
    """Solde réel d'un livret à une date, saisi à la main : il fait foi (voir holdings._Ledger)."""
    _savings_account(conn, account_id)
    day = body.day or _today()
    if day > _today():
        raise HTTPException(422, "la date ne peut pas être dans le futur")
    last = conn.execute("SELECT MAX(statement_date) FROM sections WHERE account_id = ? AND status = 'ok'",
                        (account_id,)).fetchone()[0]
    if last is not None and day.isoformat() < last:
        raise HTTPException(422, f"date antérieure au dernier relevé ({last}) : le relevé fait foi")
    with conn:
        holdings.set_manual_balance(conn, account_id, day, _amount_cents(body.amount),
                                    datetime.now(timezone.utc).isoformat())
    return {"ok": True}


@router.delete("/balance/{account_id}")
def clear_balance(account_id: int, conn: Annotated[sqlite3.Connection, Depends(get_conn)]):
    _savings_account(conn, account_id)
    with conn:
        holdings.clear_manual_balance(conn, account_id)
    return {"ok": True}


class GroupBody(BaseModel):
    group: str | None = None        # ex. "Altcoins" ; None : l'actif redevient une catégorie à lui seul


def _key(raw: str, limit: int, what: str) -> str:
    text = raw.strip()
    if not text or len(text) > limit or not text.isprintable():
        raise HTTPException(422, f"{what} invalide")
    return text


@router.put("/crypto/group/{asset_key}")
def set_crypto_group(asset_key: str, body: GroupBody, conn: Annotated[sqlite3.Connection, Depends(get_conn)]):
    """Range une crypto dans un groupe (ex. « Altcoins ») de la répartition, ou l'en retire."""
    key = _key(asset_key, holdings.ASSET_KEY_MAX, "actif")
    group = None if body.group is None else _key(body.group, holdings.GROUP_NAME_MAX, "nom de groupe")
    with conn:
        holdings.set_crypto_group(conn, key, group)
    return {"ok": True}


class MergeBody(BaseModel):
    source: str                     # clé d'une catégorie de la répartition : actif, ou « group:<nom> »
    target: str
    name: str                       # nom du groupe créé quand la cible est un actif hors groupe (son symbole)


def _category_key(raw: str) -> str:
    if raw.startswith(holdings.GROUP_PREFIX):
        return holdings.GROUP_PREFIX + _key(raw[len(holdings.GROUP_PREFIX):], holdings.GROUP_NAME_MAX, "groupe")
    return _key(raw, holdings.ASSET_KEY_MAX, "actif")


@router.post("/crypto/merge")
def merge_crypto(body: MergeBody, conn: Annotated[sqlite3.Connection, Depends(get_conn)]):
    """Fusionne deux cryptos de la répartition (ex. WBTC dans BTC) : elles ne forment plus qu'une part."""
    source, target = _category_key(body.source), _category_key(body.target)
    name = _key(body.name, holdings.GROUP_NAME_MAX, "nom de groupe")
    try:
        with conn:
            group = holdings.merge_crypto(conn, source, target, name)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    return {"ok": True, "group": group}


TAB = Tab("epargne", "Épargne", 40, router, group="patrimoine")
