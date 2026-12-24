"""Jusqu'où les données d'une sélection de comptes sont connues, et à partir de quand elles ont du retard."""
import sqlite3

STALE_DAYS = 5                  # retard des données toléré : week-end, délai de la banque


def last_covered(conn: sqlite3.Connection, account_ids: list[int] | None) -> str | None:
    """Dernier jour couvert par un relevé retenu ou une synchro réussie des comptes choisis : sans lui, une semaine
    sans dépense sur un compte à jour passerait pour des données manquantes."""
    chosen, params = "a.kind = 'checking'", []
    if account_ids is not None:
        chosen, params = f"a.id IN ({','.join('?' * len(account_ids))})", list(account_ids)
    return conn.execute(
        f"""SELECT MAX(day) FROM (
                SELECT s.statement_date AS day FROM sections s JOIN accounts a ON a.id = s.account_id
                WHERE s.status = 'ok' AND {chosen}
                UNION ALL
                SELECT substr(e.last_sync_at, 1, 10) FROM external_accounts e JOIN accounts a ON a.id = e.account_id
                WHERE e.ignored = 0 AND {chosen})""", params * 2).fetchone()[0]
