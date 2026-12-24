"""Onglet « Relevés » : documents importés et leurs sections (statut de réconciliation, écart, opérations).

Les actions (trancher un conflit, supprimer un relevé, ré-analyser) passent par les routes du cœur
`/api/sections/{id}/resolve`, `DELETE /api/documents/{id}` et `/api/reanalyse`. `other_ok` indique qu'une autre
version de la section (même compte, même date) est retenue : un conflit sans elle (sa version retenue a été
supprimée) s'importe tel quel s'il est accepté. `continuity_gaps` signale les relevés dont le solde de départ ne suit
pas le relevé précédent. Aucun numéro de compte complet n'est exposé : seulement ses 4 derniers caractères.
"""
import sqlite3
from collections import defaultdict
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends

from app.analytics.periods import Period, month_keys
from app.deps import get_conn
from app.importer.amounts import from_cents
from app.tabs.registry import Tab
from app.web_json import mask_numbers, to_jsonable

router = APIRouter()


def _error_message(status: str, gap_cents: int, message: str | None) -> str | None:
    """Motif d'une section en erreur : celui enregistré (ex. collision d'identités), sinon l'écart."""
    if status != "error":
        return None
    if message:
        return mask_numbers(message)
    return f"écart de {from_cents(gap_cents):.2f} €".replace(".", ",")


def _continuity_gaps(conn: sqlite3.Connection) -> list[dict]:
    """Trous entre deux relevés retenus d'un même compte : le solde de départ du second n'est pas la clôture du premier,
    même en y ajoutant les opérations synchronisées entre les deux. Chaque relevé est juste pris seul : sans ce
    contrôle, un relevé oublié manque dans tous les totaux sans que rien ne le dise.

    `gap` : somme des opérations absentes (négative : des dépenses). `missing_months` : mois sans relevé entre les
    deux ; `pending_dates` : relevés de cet intervalle importés mais à trancher ou en erreur. Information seulement."""
    pending: dict[int, list[str]] = defaultdict(list)
    for account_id, day in conn.execute("SELECT DISTINCT account_id, statement_date FROM sections "
                                        "WHERE status IN ('error', 'conflict') ORDER BY statement_date"):
        pending[account_id].append(day)
    gaps = []
    before: dict[int, tuple[str, int | None]] = {}              # compte -> (date, clôture) du relevé précédent
    for sid, account_id, label, number, day, opening, closing in conn.execute(
            """SELECT s.id, s.account_id, a.label, a.number, s.statement_date, s.opening_cents, s.closing_cents
               FROM sections s JOIN accounts a ON a.id = s.account_id WHERE s.status = 'ok'
               ORDER BY s.account_id, s.statement_date, s.id"""):
        previous, known = before.get(account_id, (day, None))
        before[account_id] = (day, closing)
        if known is None or opening is None or opening == known:
            continue
        moved = conn.execute("SELECT COALESCE(SUM(amount_cents), 0) FROM transactions WHERE account_id = ? "
                             "AND section_id IS NULL AND op_date > ? AND op_date <= ?",
                             (account_id, previous, day)).fetchone()[0]
        gap = opening - known - moved
        if gap == 0:
            continue
        waiting = [d for d in pending[account_id] if previous < d < day]
        between = month_keys(Period(date.fromisoformat(previous), date.fromisoformat(day)))[1:-1]
        gaps.append({"section_id": sid, "account_label": mask_numbers(label), "number_tail": number[-4:],
                     "previous_date": previous, "statement_date": day, "gap": from_cents(gap),
                     "missing_months": [m for m in between if m not in {d[:7] for d in waiting}],
                     "pending_dates": waiting})
    return gaps


@router.get("/list")
def list_documents(conn: Annotated[sqlite3.Connection, Depends(get_conn)]):
    sections: dict[int, list[dict]] = {}
    for sid, doc_id, label, number, statement_date, status, gap_cents, message, tx_count, other_ok in conn.execute(
            """SELECT s.id, s.document_id, a.label, a.number, s.statement_date, s.status, s.gap_cents, s.message,
                      (SELECT COUNT(*) FROM transactions t WHERE t.section_id = s.id),
                      EXISTS (SELECT 1 FROM sections o WHERE o.account_id = s.account_id
                              AND o.statement_date = s.statement_date AND o.status = 'ok' AND o.id != s.id)
               FROM sections s JOIN accounts a ON a.id = s.account_id ORDER BY s.id"""):
        sections.setdefault(doc_id, []).append({
            "id": sid, "account_label": mask_numbers(label), "number_tail": number[-4:],
            "statement_date": statement_date, "status": status, "gap": from_cents(gap_cents),
            "tx_count": tx_count, "other_ok": bool(other_ok),
            "message": _error_message(status, gap_cents, message)})
    documents = [{"id": doc_id, "filename": mask_numbers(filename), "statement_date": statement_date,
                  "imported_at": imported_at, "sections": sections.get(doc_id, [])}
                 for doc_id, filename, statement_date, imported_at in conn.execute(
                     "SELECT id, filename, statement_date, imported_at FROM documents "
                     "ORDER BY statement_date DESC, imported_at DESC, id DESC")]
    return to_jsonable({"documents": documents, "continuity_gaps": _continuity_gaps(conn)})


TAB = Tab("releves", "Relevés", 60, router, group="reglages")
