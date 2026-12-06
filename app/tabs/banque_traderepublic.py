"""Trade Republic : section de l'onglet Connexions (connexion confirmée sur le téléphone, PEA et compte-titres en
lecture seule).

Les positions sont des relevés de portefeuille : elles se lisent dans GET /tabs/banque/wallets (provider
'traderepublic') et dans l'onglet Épargne. Renommer un compte passe par les routes des portefeuilles.

Ni le PIN, ni le numéro complet (seulement ses 2 derniers chiffres), ni un cookie ne sont renvoyés ; les champs
sensibles du corps sont exclus de la représentation des modèles (`repr=False`).
"""
import sqlite3
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app.deps import get_conn
from app.sources.solana.runtime import RefreshBusy
from app.sources.traderepublic.client import TRError
from app.sources.traderepublic.runtime import ADDRESSES, PROVIDER, LoginInvalid, NotConfigured, TradeRepublicRuntime

router = APIRouter()


class LoginBody(BaseModel):
    phone: str | None = Field(default=None, repr=False)     # omis : numéro de la session enregistrée
    pin: str = Field(repr=False)


class CodeBody(BaseModel):
    code: str = Field(repr=False)


def _runtime(request: Request) -> TradeRepublicRuntime:
    return request.app.state.traderepublic


def _login_call(fn) -> dict:
    """Étape de connexion : saisie mal formée → 422, Trade Republic injoignable → 502 (message générique)."""
    try:
        return fn()
    except LoginInvalid as exc:
        raise HTTPException(422, str(exc)) from None
    except TRError as exc:
        raise HTTPException(502, exc.message) from None


def _wallets(conn: sqlite3.Connection) -> list[dict]:
    """Comptes Trade Republic existants (PEA puis CTO), avec leur dernière actualisation ; aucun montant."""
    by_address = {address: kind for kind, address in ADDRESSES.items()}
    found = {by_address[address]: {"kind": by_address[address], "id": wallet_id, "label": label,
                                   "last_sync_at": last_sync, "last_error": last_error}
             for wallet_id, address, label, last_sync, last_error in conn.execute(
                 "SELECT id, address, label, last_sync_at, last_error FROM wallets WHERE provider = ?", (PROVIDER,))
             if address in by_address}
    return [found[kind] for kind in ADDRESSES if kind in found]


@router.get("")
def status(request: Request, conn: Annotated[sqlite3.Connection, Depends(get_conn)]):
    return {**_runtime(request).state(), "wallets": _wallets(conn)}


@router.post("/login")
def login(body: LoginBody, request: Request):
    """Numéro et PIN envoyés à Trade Republic ; la connexion se confirme ensuite sur le téléphone (voir /login/poll)."""
    return _login_call(lambda: _runtime(request).start_login(body.phone, body.pin))


@router.post("/login/poll")
def poll(request: Request):
    """Une interrogation de Trade Republic au plus : l'interface rappelle cette route tant que l'état est `pending`."""
    return _login_call(_runtime(request).poll_login)


@router.post("/login/code")
def code(body: CodeBody, request: Request):
    return _login_call(lambda: _runtime(request).send_code(body.code))


@router.post("/refresh")
def refresh(request: Request):
    try:
        summary = _runtime(request).refresh("manuelle")
    except NotConfigured as exc:
        raise HTTPException(503, "compte Trade Republic non relié") from exc
    except RefreshBusy as exc:
        raise HTTPException(409, "une actualisation est déjà en cours") from exc
    return {"refreshed": summary.refreshed, "errors": summary.errors}


@router.delete("/session")
def logout(request: Request):
    """Supprime la session enregistrée ; les comptes et leur historique restent dans Épargne."""
    _runtime(request).logout()
    return {"ok": True}
