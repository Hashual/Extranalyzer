import calendar
import re
import sqlite3
import unicodedata
from datetime import date


def fold(text: str) -> str:
    """Majuscules sans accents : comparaison insensible à la casse et aux accents."""
    return unicodedata.normalize("NFD", text).encode("ascii", "ignore").decode().upper()


def account_kind_from_label(label: str) -> str:
    upper = fold(label)
    if "LIVRET" in upper or "EPARGNE" in upper:
        return "savings"
    return "checking"


MIN_NUMBER_DIGITS = 8     # numéro trop court pour être reconnu dans un IBAN sans ambiguïté


def _digits(text: str) -> str:
    return "".join(c for c in text if c.isdigit())


def upsert_account(conn: sqlite3.Connection, number: str, label: str) -> int:
    """Compte du numéro `number`, sinon le compte créé par une source externe dont l'IBAN contient ce numéro (un
    seul candidat), sinon un nouveau compte."""
    row = conn.execute("SELECT id FROM accounts WHERE number = ?", (number,)).fetchone()
    if row is not None:
        return row[0]
    digits = _digits(number)
    if len(digits) >= MIN_NUMBER_DIGITS:
        found = [i for i, n in conn.execute("SELECT id, number FROM accounts WHERE source != 'pdf' ORDER BY id")
                 if digits in _digits(n)]
        if len(found) == 1:
            return found[0]
    cur = conn.execute(
        "INSERT INTO accounts(number, label, kind) VALUES (?, ?, ?)",
        (number, label, account_kind_from_label(label)),
    )
    return cur.lastrowid


# --- Documents, sections, transactions (aucune fonction ne valide : l'appelant gère la transaction) ---

def document_id_by_sha(conn: sqlite3.Connection, sha256: str) -> int | None:
    row = conn.execute("SELECT id FROM documents WHERE sha256 = ?", (sha256,)).fetchone()
    return None if row is None else row[0]


def insert_document(conn: sqlite3.Connection, sha256: str, filename: str, stored_path: str, parser: str,
                    statement_date: str, imported_at: str) -> int:
    cur = conn.execute(
        "INSERT INTO documents(sha256, filename, stored_path, parser, statement_date, imported_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (sha256, filename, stored_path, parser, statement_date, imported_at),
    )
    return cur.lastrowid


def list_documents(conn: sqlite3.Connection) -> list[tuple[int, str]]:
    """(id, stored_path) de chaque document, dans l'ordre d'import."""
    return conn.execute("SELECT id, stored_path FROM documents ORDER BY id").fetchall()


def set_document_parser(conn: sqlite3.Connection, document_id: int, parser: str) -> None:
    conn.execute("UPDATE documents SET parser = ? WHERE id = ?", (parser, document_id))


def insert_section(conn: sqlite3.Connection, document_id: int, account_id: int, statement_date: str,
                   opening_cents: int, closing_cents: int, gap_cents: int, status: str,
                   content_hash: str, message: str | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO sections(document_id, account_id, statement_date, opening_cents, closing_cents, "
        "gap_cents, status, content_hash, message) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (document_id, account_id, statement_date, opening_cents, closing_cents, gap_cents, status,
         content_hash, message),
    )
    return cur.lastrowid


def update_section(conn: sqlite3.Connection, section_id: int, opening_cents: int, closing_cents: int,
                   gap_cents: int, status: str, content_hash: str, message: str | None = None) -> None:
    """Met à jour la section ; `message` (motif d'erreur hors écart) remplace le précédent."""
    conn.execute(
        "UPDATE sections SET opening_cents = ?, closing_cents = ?, gap_cents = ?, status = ?, "
        "content_hash = ?, message = ? WHERE id = ?",
        (opening_cents, closing_cents, gap_cents, status, content_hash, message, section_id),
    )


def set_section_status(conn: sqlite3.Connection, section_id: int, status: str) -> None:
    conn.execute("UPDATE sections SET status = ? WHERE id = ?", (status, section_id))


def get_section(conn: sqlite3.Connection, section_id: int) -> tuple | None:
    """(document_id, account_id, account_number, statement_date, status, stored_path) ou None."""
    return conn.execute(
        "SELECT s.document_id, s.account_id, a.number, s.statement_date, s.status, d.stored_path "
        "FROM sections s JOIN accounts a ON a.id = s.account_id JOIN documents d ON d.id = s.document_id "
        "WHERE s.id = ?",
        (section_id,),
    ).fetchone()


def find_ok_section(conn: sqlite3.Connection, account_id: int, statement_date: str,
                    exclude_id: int | None = None) -> tuple[int, str] | None:
    """(id, content_hash) de la section `ok` du même compte et de la même date, s'il y en a une."""
    return conn.execute(
        "SELECT id, content_hash FROM sections WHERE account_id = ? AND statement_date = ? "
        "AND status = 'ok' AND id IS NOT ? ORDER BY id LIMIT 1",
        (account_id, statement_date, exclude_id),
    ).fetchone()


def find_document_section(conn: sqlite3.Connection, document_id: int, account_id: int,
                          statement_date: str) -> tuple[int, str] | None:
    """(id, status) de la section de ce document pour ce compte et cette date."""
    return conn.execute(
        "SELECT id, status FROM sections WHERE document_id = ? AND account_id = ? AND statement_date = ? "
        "ORDER BY id LIMIT 1",
        (document_id, account_id, statement_date),
    ).fetchone()


def delete_section_transactions(conn: sqlite3.Connection, section_id: int) -> list[int]:
    """Supprime les transactions de la section ; renvoie les ids des anciennes jambes miroir (hors section)
    dont le lien vers elles est levé : leur catégorie copiée est à recalculer par l'appelant."""
    unmirrored = [r[0] for r in conn.execute(
        "SELECT id FROM transactions WHERE section_id IS NOT ? "
        "AND mirror_of IN (SELECT id FROM transactions WHERE section_id = ?)", (section_id, section_id))]
    conn.execute(
        "UPDATE transactions SET mirror_of = NULL "
        "WHERE mirror_of IN (SELECT id FROM transactions WHERE section_id = ?)",
        (section_id,),
    )
    conn.execute("DELETE FROM transactions WHERE section_id = ?", (section_id,))
    return unmirrored


def section_transactions(conn: sqlite3.Connection, section_id: int) -> list[tuple[str, str, int]]:
    """(tx_key, op_date, amount_cents) des transactions de la section, dans l'ordre du relevé."""
    return conn.execute("SELECT tx_key, op_date, amount_cents FROM transactions WHERE section_id = ? ORDER BY id",
                        (section_id,)).fetchall()


def manual_overrides_for(conn: sqlite3.Connection, tx_keys: list[str]) -> dict[str, int]:
    """{tx_key: category_id} des reclassements manuels portant sur l'une des `tx_keys`."""
    found: dict[str, int] = {}
    for start in range(0, len(tx_keys), 500):
        chunk = tx_keys[start:start + 500]
        found.update(conn.execute(f"SELECT tx_key, category_id FROM manual_overrides "
                                  f"WHERE tx_key IN ({','.join('?' * len(chunk))})", chunk).fetchall())
    return found


def move_manual_overrides(conn: sqlite3.Connection, moves: dict[str, str]) -> int:
    """Reporte chaque reclassement manuel de l'ancienne identité (clé) sur la nouvelle (valeur), sans
    jamais écraser un reclassement qui reste sur sa cible (ni deux reports vers la même cible) : ceux-là
    restent sur leur ancienne identité. Renvoie le nombre de reclassements non reportés."""
    categories = manual_overrides_for(conn, list(moves))
    staying = set(manual_overrides_for(conn, list(set(moves.values())))) - set(categories)
    pending = dict(categories)
    while True:     # un reclassement qui reste en place peut à son tour bloquer celui qui le visait
        applied: dict[str, str] = {}
        blocked = [old for old in pending if moves[old] in staying or applied.setdefault(moves[old], old) != old]
        if not blocked:
            break
        for old in blocked:
            staying.add(old)
            del pending[old]
    for old_key in pending:
        conn.execute("DELETE FROM manual_overrides WHERE tx_key = ?", (old_key,))
    for old_key, category_id in pending.items():
        conn.execute("INSERT INTO manual_overrides(tx_key, category_id) VALUES (?, ?)", (moves[old_key], category_id))
    return len(categories) - len(pending)


# --- Mois de prise en compte (`month_overrides` ; `transactions.moved_to` en est dérivé) ---

MAX_MONTH_SHIFT = 12
_MONTH = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")


def moved_date(op_date: str, month: str | None) -> str | None:
    """Jour de `month` (« AAAA-MM ») le plus proche de `op_date` : le 1er s'il vient après, le dernier s'il vient avant.
    None si l'opération compte dans le mois de sa date."""
    if month is None or month == op_date[:7]:
        return None
    last = calendar.monthrange(int(month[:4]), int(month[5:]))[1]
    return f"{month}-{1 if month > op_date[:7] else last:02d}"


def set_counted_month(conn: sqlite3.Connection, tx_id: int, month: str | None) -> None:
    """Compte l'opération dans `month` (None, ou le mois de sa date : annule). ValueError si le mois est invalide ou à
    plus de MAX_MONTH_SHIFT mois de la date, ou si l'opération est la jambe miroir d'un virement interne."""
    row = conn.execute("SELECT tx_key, op_date, mirror_of FROM transactions WHERE id = ?", (tx_id,)).fetchone()
    if row is None:
        raise ValueError(f"transaction {tx_id} introuvable")
    key, op_date, mirror_of = row
    if mirror_of is not None:
        raise ValueError("cette opération suit le virement interne dont elle est l'autre côté : c'est lui qu'il faut "
                         "compter dans un autre mois")
    if month is not None:
        if not _MONTH.fullmatch(month):
            raise ValueError("mois attendu au format AAAA-MM")
        day = date.fromisoformat(op_date)
        if abs((int(month[:4]) - day.year) * 12 + int(month[5:]) - day.month) > MAX_MONTH_SHIFT:
            raise ValueError(f"le mois choisi doit être à {MAX_MONTH_SHIFT} mois au plus de la date de l'opération")
    if month is None or month == op_date[:7]:
        conn.execute("DELETE FROM month_overrides WHERE tx_key = ?", (key,))
    else:
        conn.execute("INSERT INTO month_overrides(tx_key, month) VALUES (?, ?) "
                     "ON CONFLICT(tx_key) DO UPDATE SET month = excluded.month", (key, month))
    refresh_moved(conn)


def refresh_moved(conn: sqlite3.Connection) -> None:
    """Aligne `moved_to` sur les mois choisis ; une jambe miroir suit sa source. N'écrit que ce qui change."""
    rows = conn.execute(
        "SELECT t.id, t.op_date, t.moved_to, o.month FROM transactions t "
        "LEFT JOIN transactions s ON s.id = t.mirror_of "
        "LEFT JOIN month_overrides o ON o.tx_key = COALESCE(s.tx_key, t.tx_key) "
        "WHERE t.moved_to IS NOT NULL OR o.month IS NOT NULL").fetchall()
    changes = [(new, tx_id) for tx_id, op_date, current, month in rows
               if (new := moved_date(op_date, month)) != current]
    conn.executemany("UPDATE transactions SET moved_to = ? WHERE id = ?", changes)


def month_override_keys(conn: sqlite3.Connection, tx_keys: list[str]) -> set[str]:
    """Parmi `tx_keys`, ceux que l'utilisateur compte dans un autre mois."""
    found: set[str] = set()
    for start in range(0, len(tx_keys), 500):
        chunk = tx_keys[start:start + 500]
        found.update(r[0] for r in conn.execute(
            f"SELECT tx_key FROM month_overrides WHERE tx_key IN ({','.join('?' * len(chunk))})", chunk))
    return found


def move_month_overrides(conn: sqlite3.Connection, moves: dict[str, str]) -> None:
    """Reporte le mois choisi de l'ancienne identité (clé) sur la nouvelle (valeur), supposée libre."""
    conn.executemany("UPDATE OR IGNORE month_overrides SET tx_key = ? WHERE tx_key = ?",
                     [(new, old) for old, new in moves.items()])


def receipt_linked_keys(conn: sqlite3.Connection, tx_keys: list[str]) -> set[str]:
    """Parmi `tx_keys`, ceux qu'un ticket de caisse relie (lien auto ou manuel, même cassé)."""
    found: set[str] = set()
    for start in range(0, len(tx_keys), 500):
        chunk = tx_keys[start:start + 500]
        found.update(r[0] for r in conn.execute(
            f"SELECT tx_key FROM receipts WHERE tx_key IN ({','.join('?' * len(chunk))})", chunk))
    return found


def move_receipt_links(conn: sqlite3.Connection, moves: dict[str, str]) -> None:
    """Déplace `receipts.tx_key` de l'ancienne identité (clé) vers la nouvelle (valeur), sauf si la
    nouvelle est déjà reliée par un ticket : le lien reste alors sur l'ancienne identité."""
    for old_key, new_key in moves.items():
        if conn.execute("SELECT 1 FROM receipts WHERE tx_key = ?", (new_key,)).fetchone() is None:
            conn.execute("UPDATE receipts SET tx_key = ? WHERE tx_key = ?", (new_key, old_key))


def find_key_collision(conn: sqlite3.Connection, tx_keys: list[str],
                       exclude_section_id: int | None = None) -> tuple[str, str | None] | None:
    """(numéro de compte, date du relevé) de la première transaction existante portant l'une des
    `tx_keys`, hors section `exclude_section_id` ; None s'il n'y en a pas."""
    for key in tx_keys:
        row = conn.execute(
            "SELECT a.number, s.statement_date FROM transactions t JOIN accounts a ON a.id = t.account_id "
            "LEFT JOIN sections s ON s.id = t.section_id "
            "WHERE t.tx_key = ? AND COALESCE(t.section_id, -1) != COALESCE(?, -2)",
            (key, exclude_section_id),
        ).fetchone()
        if row is not None:
            return row
    return None


def api_overlap(conn: sqlite3.Connection, account_id: int, first_date: str, statement_date: str) -> bool:
    """Le compte a-t-il des opérations d'une source externe dans la période d'un relevé : de sa première opération
    (`first_date`, incluse) à `statement_date` (incluse), et après le relevé `ok` précédent du même compte ?

    Bornée par la période propre du relevé, pour qu'un relevé comble un trou entre deux périodes synchronisées."""
    previous = conn.execute("SELECT MAX(statement_date) FROM sections WHERE account_id = ? AND status = 'ok' "
                            "AND statement_date < ?", (account_id, statement_date)).fetchone()[0]
    return conn.execute("SELECT 1 FROM transactions WHERE account_id = ? AND section_id IS NULL AND source != 'pdf' "
                        "AND op_date >= ? AND op_date <= ? AND (? IS NULL OR op_date > ?) LIMIT 1",
                        (account_id, first_date, statement_date, previous, previous)).fetchone() is not None


def list_document_sections(conn: sqlite3.Connection, document_id: int) -> list[tuple]:
    """(id, numéro de compte, statement_date, status, gap_cents) des sections du document."""
    return conn.execute(
        "SELECT s.id, a.number, s.statement_date, s.status, s.gap_cents FROM sections s "
        "JOIN accounts a ON a.id = s.account_id WHERE s.document_id = ? ORDER BY s.id",
        (document_id,),
    ).fetchall()


def insert_transaction(conn: sqlite3.Connection, section_id: int | None, account_id: int, tx_key: str,
                       op_date: str, value_date: str | None, label: str, label_norm: str,
                       amount_cents: int, source: str = "pdf") -> int:
    """Insère une transaction ; reclassement manuel et mois de prise en compte existants pour `tx_key` sont ré-appliqués.

    `section_id` None : opération d'une source externe (`source`), sans relevé."""
    row = conn.execute("SELECT category_id FROM manual_overrides WHERE tx_key = ?", (tx_key,)).fetchone()
    category_id, manual = (None, 0) if row is None else (row[0], 1)
    month = conn.execute("SELECT month FROM month_overrides WHERE tx_key = ?", (tx_key,)).fetchone()
    cur = conn.execute(
        "INSERT INTO transactions(section_id, account_id, tx_key, op_date, value_date, label, label_norm, "
        "amount_cents, category_id, manual, classified_by, source, moved_to) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (section_id, account_id, tx_key, op_date, value_date, label, label_norm, amount_cents,
         category_id, manual, 'manual' if manual else None, source, moved_date(op_date, month and month[0])),
    )
    return cur.lastrowid


def get_document_path(conn: sqlite3.Connection, document_id: int) -> str | None:
    """`stored_path` du document, ou None s'il n'existe pas."""
    row = conn.execute("SELECT stored_path FROM documents WHERE id = ?", (document_id,)).fetchone()
    return None if row is None else row[0]


def other_versions(conn: sqlite3.Connection, account_id: int, statement_date: str,
                   exclude_document_id: int) -> list[tuple[int, str]]:
    """(id, status) des sections du même compte et de la même date dans les autres documents."""
    return conn.execute(
        "SELECT id, status FROM sections WHERE account_id = ? AND statement_date = ? AND document_id != ? "
        "ORDER BY id",
        (account_id, statement_date, exclude_document_id),
    ).fetchall()


def delete_document_rows(conn: sqlite3.Connection, document_id: int) -> None:
    """Supprime les sections puis le document (leurs transactions doivent déjà avoir été supprimées)."""
    conn.execute("DELETE FROM sections WHERE document_id = ?", (document_id,))
    conn.execute("DELETE FROM documents WHERE id = ?", (document_id,))
