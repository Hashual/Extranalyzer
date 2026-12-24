"""Onglet « Fiscalité » : quoi déclarer, où et avec quels documents, pour l'année du fichier de règles le plus récent
(`app/fiscal/regles_<année>.toml`). La période et les comptes de la barre commune ne s'y appliquent pas."""
import sqlite3
from datetime import date, datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.deps import get_conn
from app.fiscal import summary as fiscal
from app.fiscal.rules import latest
from app.importer.amounts import from_cents
from app.tabs.registry import Tab
from app.web_json import mask_numbers, to_jsonable

router = APIRouter()


def _today() -> date:
    return date.today()


def _euros(topic: dict) -> dict:
    return {**topic, "operations_total": from_cents(topic["operations_total"]),
            "facts": [{**f, "amount": None if f["amount"] is None else from_cents(f["amount"])} for f in topic["facts"]],
            "operations": [{**o, "label": mask_numbers(o["label"]), "amount": from_cents(o["amount"])}
                           for o in topic["operations"]]}


@router.get("/summary")
def summary(conn: Annotated[sqlite3.Connection, Depends(get_conn)]):
    found = fiscal.summary(conn, latest(), _today())
    return to_jsonable({**found, "topics": [_euros(t) for t in found["topics"]]})


class MarkBody(BaseModel):
    answer: str | None = Field(None, max_length=40)
    status: Literal["done", "not_concerned"] | None = None


@router.put("/topics/{topic_id}")
def put_mark(topic_id: str, body: MarkBody, conn: Annotated[sqlite3.Connection, Depends(get_conn)]):
    """Remplace la réponse et l'état de la fiche (les deux vides : la fiche redevient comme neuve)."""
    try:
        with conn:
            fiscal.set_mark(conn, latest(), topic_id, body.answer, body.status,
                            datetime.now(timezone.utc).isoformat(timespec="seconds"))
    except fiscal.UnknownTopic:
        raise HTTPException(404, "fiche introuvable") from None
    except fiscal.UnknownAnswer:
        raise HTTPException(422, "réponse inconnue pour cette fiche") from None
    return {"ok": True}


TAB = Tab("fiscalite", "Fiscalité", 45, router, group="patrimoine")
