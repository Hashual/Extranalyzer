"""Moteur de règles de classement et reclassement manuel.

Aucune fonction ne valide : l'appelant possède la transaction. Les transactions `manual=1` ne sont
jamais modifiées par les règles.
"""
import logging
import re
import sqlite3
from dataclasses import dataclass
from typing import Literal

log = logging.getLogger(__name__)

MATCHES = ("contains", "startswith", "regex")
DIRECTIONS = (None, "debit", "credit")
_UPDATABLE = {"pattern", "match", "category_id", "direction", "account_id", "priority"}


@dataclass(frozen=True)
class _Rule:
    id: int
    pattern: str
    match: str
    direction: str | None
    account_id: int | None
    category_id: int


def default_priority(pattern: str, match: str, direction: str | None, account_id: int | None) -> int:
    return (10 * len(pattern) + (5 if direction else 0) + (5 if account_id is not None else 0)
            + (3 if match == "startswith" else 0))


# --- Expressions régulières trop lentes ------------------------------------------------------------------------
# `re` essaie une à une toutes les façons de répartir le texte entre des répétitions voisines, et fige tout le serveur
# pendant ce temps : `(\w+\s?)+:` prend plusieurs secondes sur un seul libellé, et une règle est rejouée à chaque
# import et à chaque démarrage. Le coût est estimé d'après la structure du motif, avant de l'exécuter.

MAX_REGEX_LEN = 200
_LABEL_LEN = 100                 # ordre de grandeur d'un libellé
_MAX_SPLITS = 3 * 10 ** 6        # trois répétitions libres ; au-delà, des dizaines de millisecondes par libellé
_SAMPLE = frozenset(map(chr, range(32, 127))) | {"é"}


class _TooSlow(Exception):
    pass


@dataclass(frozen=True)
class _Splits:
    """Répartitions possibles du texte déjà lu : `total`, dont `last` dues aux répétitions qui précèdent
    immédiatement, lesquelles acceptent les caractères `chars`."""
    total: int
    last: int = 1
    chars: frozenset[str] = frozenset()


def _spread(s: _Splits, chars: frozenset[str], low: int, high: int) -> _Splits:
    r"""Ajoute un élément répété de `low` à `high` fois. Il ne multiplie les répartitions que s'il accepte des
    caractères de ses voisins : la frontière est libre dans `.*\w+`, imposée par le texte dans `\w+\s+`."""
    choices = min(high - low + 1, _LABEL_LEN)
    if chars & s.chars:
        total, last = s.total * choices, choices if low else s.last * choices
    else:
        last = choices if low else max(s.last, choices)
        total = s.total // s.last * last
    if total > _MAX_SPLITS:
        raise _TooSlow
    return _Splits(total, last, chars if low else chars | s.chars)


def _worst(*splits: _Splits) -> _Splits:
    return _Splits(max(s.total for s in splits), 1, _SAMPLE)


def _chars(atom) -> frozenset[str]:
    compiled = re._compiler.compile(atom, re.IGNORECASE)
    return frozenset(c for c in _SAMPLE if compiled.fullmatch(c))


def _ambiguous(body) -> bool:
    """Vrai si le contenu d'une répétition peut lire le même texte de plusieurs façons."""
    low, high = body.getwidth()
    return low != high or any(op in repr(body) for op in ("BRANCH", "ASSERT", "GROUPREF"))


def _scan(items, s: _Splits, nested: bool = False) -> _Splits:
    """Parcourt l'arbre de `re._parser` ; lève _TooSlow si le motif laisse trop de répartitions possibles."""
    for i, (op, av) in enumerate(items):
        name = str(op)
        if name == "AT":
            s = _Splits(1) if str(av) == "AT_BEGINNING" else s
        elif name == "LITERAL":          # une lettre imposée n'occupe guère qu'une place sur dix
            s = _spread(s, _chars(items[i:i + 1]), 1, 1)
            s = _Splits(max(s.total // 10, 1))
        elif name == "SUBPATTERN":
            s = _scan(av[-1], s, nested)
        elif name == "ATOMIC_GROUP":
            s = _scan(av, s, nested)
        elif name in ("ASSERT", "ASSERT_NOT"):
            _scan(av[1], s, nested)      # ne consomme rien
        elif name == "BRANCH":
            s = _worst(*(_scan(branch, s, nested) for branch in av[1]))
        elif name == "GROUPREF_EXISTS":
            s = _worst(*(_scan(branch or [], s, nested) for branch in av[1:]))
        elif name.endswith("REPEAT"):    # au plus, au moins ou possessive
            low, high, body = av
            if not _ambiguous(body):
                s = _spread(s, _chars(body) if body.getwidth() == (1, 1) else _SAMPLE, low, high)
                continue
            if high > (1 if nested else 9):
                raise _TooSlow
            for _ in range(high):
                s = _worst(s, _scan(body, s, nested or high > 1))
        elif name in ("ANY", "IN", "NOT_LITERAL"):
            s = _spread(s, _chars(items[i:i + 1]), 1, 1)
        elif name == "GROUPREF":
            s = _spread(s, _SAMPLE, 1, 1)
        else:
            raise NotImplementedError(name)
    return s


def _check_cost(pattern: str) -> None:
    if len(pattern) > MAX_REGEX_LEN:
        raise ValueError(f"expression régulière trop longue ({MAX_REGEX_LEN} caractères au plus)")
    try:
        # Une recherche peut commencer à chaque lettre du libellé.
        _scan(re._parser.parse(pattern, re.IGNORECASE), _Splits(_LABEL_LEN))
    except _TooSlow:
        raise ValueError("expression régulière trop lente : elle enchaîne ou imbrique trop de répétitions (« .* », "
                         "« + »…) ; séparez-les par du texte fixe ou choisissez « contient »") from None
    except Exception as exc:       # module privé de Python, arbre inattendu : ne pas bloquer un motif valable
        log.warning("coût d'une expression régulière non vérifié (%s)", type(exc).__name__)


def _validate(pattern: str, match: str, direction: str | None, *, check_cost: bool = True) -> None:
    if match not in MATCHES:
        raise ValueError(f"type de correspondance inconnu : {match!r}")
    if direction not in DIRECTIONS:
        raise ValueError(f"sens inconnu : {direction!r}")
    if not pattern:
        raise ValueError("motif vide")
    if match == "regex":
        if check_cost:
            _check_cost(pattern)
        try:
            re.compile(pattern, re.IGNORECASE)
        except (re.error, OverflowError, RecursionError) as exc:
            raise ValueError(f"expression régulière invalide : {exc}") from exc


def _matches(rule: _Rule, label_norm: str, amount_cents: int, account_id: int) -> bool:
    if rule.account_id is not None and rule.account_id != account_id:
        return False
    if rule.direction == "debit" and amount_cents >= 0:
        return False
    if rule.direction == "credit" and amount_cents <= 0:
        return False
    if rule.match == "regex":
        return re.search(rule.pattern, label_norm, re.IGNORECASE) is not None
    label, pattern = label_norm.casefold(), rule.pattern.casefold()
    return label.startswith(pattern) if rule.match == "startswith" else pattern in label


def _rules_by_precedence(conn: sqlite3.Connection) -> list[_Rule]:
    return [_Rule(*row) for row in conn.execute(
        "SELECT id, pattern, match, direction, account_id, category_id FROM rules "
        "ORDER BY priority DESC, id ASC")]


def _in_clause(ids: list[int]) -> str:
    return ",".join("?" * len(ids))


def _non_manual_rows(conn: sqlite3.Connection, tx_ids: list[int] | None) -> list[tuple]:
    sql = ("SELECT id, label_norm, amount_cents, account_id FROM transactions "
           "WHERE manual = 0 AND mirror_of IS NULL")      # la jambe miroir suit sa source
    if tx_ids is None:
        return conn.execute(sql).fetchall()
    rows = []
    for start in range(0, len(tx_ids), 500):     # reste sous la limite de variables SQLite
        chunk = tx_ids[start:start + 500]
        rows += conn.execute(f"{sql} AND id IN ({_in_clause(chunk)})", chunk).fetchall()
    return rows


def sync_mirrors(conn: sqlite3.Connection, source_ids: list[int] | None = None) -> None:
    """Aligne la catégorie des jambes miroir sur celle de leur jambe source (toutes si `source_ids` est None).

    N'écrit que les jambes miroir dont l'état diffère.
    """
    sql = ("UPDATE transactions AS m SET category_id = s.category_id, rule_id = NULL, confidence = NULL, "
           "suggested_category_id = NULL, suggestion_reason = NULL, suggestion_support = NULL, "
           "classified_by = CASE WHEN s.category_id IS NULL THEN NULL ELSE 'pair' END "
           "FROM transactions AS s WHERE s.id = m.mirror_of "
           "AND (m.category_id IS NOT s.category_id OR m.rule_id IS NOT NULL OR m.confidence IS NOT NULL "
           "OR m.suggested_category_id IS NOT NULL OR m.suggestion_reason IS NOT NULL "
           "OR m.suggestion_support IS NOT NULL "
           "OR m.classified_by IS NOT (CASE WHEN s.category_id IS NULL THEN NULL ELSE 'pair' END)) "
           "AND m.mirror_of ")
    if source_ids is None:
        conn.execute(sql + "IS NOT NULL")
        return
    for start in range(0, len(source_ids), 500):
        chunk = source_ids[start:start + 500]
        conn.execute(sql + f"IN ({_in_clause(chunk)})", chunk)


def apply_rules(conn: sqlite3.Connection, tx_ids: list[int] | None = None) -> int:
    """Reclasse les transactions non manuelles (toutes si `tx_ids` est None) ; renvoie le nombre classées."""
    rules = _rules_by_precedence(conn)
    rows = _non_manual_rows(conn, tx_ids)
    hits, misses = [], []
    winners: dict[tuple, _Rule | None] = {}      # un même libellé revient souvent : une seule recherche par cas
    for tx_id, label_norm, amount_cents, account_id in rows:
        key = (label_norm, amount_cents > 0, amount_cents < 0, account_id)
        if key not in winners:
            winners[key] = next((r for r in rules if _matches(r, label_norm, amount_cents, account_id)), None)
        winner = winners[key]
        if winner is None:
            misses.append((tx_id,))
        else:
            hits.append((winner.category_id, winner.id, tx_id))
    # Sans règle : la ligne retombe à classer, sauf si son état est encore valable et sera recalculé plus loin
    # (`model` : repassé par le modèle ; `pair` : source d'une jambe miroir d'épargne, gardée par l'appariement).
    conn.executemany(
        "UPDATE transactions SET category_id = NULL, rule_id = NULL, classified_by = NULL WHERE id = ? "
        "AND (category_id IS NOT NULL OR rule_id IS NOT NULL OR classified_by IS NOT NULL) "
        "AND classified_by IS NOT 'model' AND NOT (classified_by = 'pair' AND EXISTS ("
        "SELECT 1 FROM transactions m JOIN accounts a ON a.id = m.account_id "
        "WHERE m.mirror_of = transactions.id AND a.kind = 'savings'))", misses)
    conn.executemany(
        "UPDATE transactions SET category_id = ?1, rule_id = ?2, classified_by = 'rule', confidence = NULL, "
        "suggested_category_id = NULL, suggestion_reason = NULL, suggestion_support = NULL WHERE id = ?3 "
        "AND (category_id IS NOT ?1 OR rule_id IS NOT ?2 OR classified_by IS NOT 'rule' OR confidence IS NOT NULL "
        "OR suggested_category_id IS NOT NULL OR suggestion_reason IS NOT NULL OR suggestion_support IS NOT NULL)",
        hits)
    sync_mirrors(conn, None if tx_ids is None else [r[0] for r in rows])
    return len(hits)


def _reclassify(conn: sqlite3.Connection) -> None:
    from app.classify.pipeline import reclassify      # import tardif : pipeline dépend de ce module
    reclassify(conn)


def create_rule(conn: sqlite3.Connection, pattern: str, match: str, category_id: int,
                direction: str | None = None, account_id: int | None = None, priority: int | None = None,
                apply_to: Literal["unclassified", "all_non_manual"] = "unclassified") -> int:
    """Crée une règle puis repasse toute la chaîne (`reclassify`) sur toutes les lignes non manuelles.

    `apply_to` n'est plus que validé (compatibilité d'API) : le classement par règle étant un état dérivé,
    la règle de plus haute priorité l'emporte partout, quelle que soit sa valeur.
    """
    if apply_to not in ("unclassified", "all_non_manual"):
        raise ValueError(f"apply_to inconnu : {apply_to!r}")
    _validate(pattern, match, direction)
    if priority is None:
        priority = default_priority(pattern, match, direction, account_id)
    rule_id = conn.execute(
        "INSERT INTO rules(pattern, match, direction, account_id, category_id, priority) "
        "VALUES (?, ?, ?, ?, ?, ?)", (pattern, match, direction, account_id, category_id, priority)).lastrowid
    _reclassify(conn)
    return rule_id


def update_rule(conn: sqlite3.Connection, rule_id: int, **fields) -> None:
    unknown = set(fields) - _UPDATABLE
    if unknown:
        raise ValueError(f"champs inconnus : {sorted(unknown)}")
    row = conn.execute("SELECT pattern, match, direction FROM rules WHERE id = ?", (rule_id,)).fetchone()
    if row is None:
        raise ValueError(f"règle {rule_id} introuvable")
    merged = dict(zip(("pattern", "match", "direction"), row)) | {
        k: v for k, v in fields.items() if k in ("pattern", "match", "direction")}
    # Le coût n'est vérifié que si le motif change : une règle plus ancienne que ce contrôle reste modifiable.
    _validate(merged["pattern"], merged["match"], merged["direction"],
              check_cost=(merged["pattern"], merged["match"]) != tuple(row[:2]))
    if fields:
        conn.execute(f"UPDATE rules SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                     (*fields.values(), rule_id))
    _reclassify(conn)


def delete_rule(conn: sqlite3.Connection, rule_id: int) -> None:
    conn.execute("UPDATE transactions SET category_id = NULL, rule_id = NULL, classified_by = NULL "
                 "WHERE rule_id = ? AND manual = 0", (rule_id,))
    conn.execute("DELETE FROM rules WHERE id = ?", (rule_id,))
    _reclassify(conn)


def set_manual_category(conn: sqlite3.Connection, tx_id: int, category_id: int | None, *,
                        reclassify_after: bool = True) -> None:
    """Pose (ou efface si `category_id` est None) la décision manuelle d'une opération.

    `reclassify_after=False` laisse l'appelant lancer `reclassify` une seule fois après un lot.
    """
    row = conn.execute("SELECT tx_key, mirror_of FROM transactions WHERE id = ?", (tx_id,)).fetchone()
    if row is None:
        raise ValueError(f"transaction {tx_id} introuvable")
    if row[1] is not None:       # jambe miroir : le changement porte sur la jambe source
        return set_manual_category(conn, row[1], category_id, reclassify_after=reclassify_after)
    tx_key = row[0]
    if category_id is None:
        conn.execute("DELETE FROM manual_overrides WHERE tx_key = ?", (tx_key,))
        conn.execute("UPDATE transactions SET manual = 0, category_id = NULL, rule_id = NULL, "
                     "classified_by = NULL WHERE id = ?", (tx_id,))
    else:
        conn.execute("INSERT INTO manual_overrides(tx_key, category_id) VALUES (?, ?) "
                     "ON CONFLICT(tx_key) DO UPDATE SET category_id = excluded.category_id", (tx_key, category_id))
        conn.execute("UPDATE transactions SET manual = 1, category_id = ?, rule_id = NULL, "
                     "classified_by = 'manual', confidence = NULL, suggested_category_id = NULL, "
                     "suggestion_reason = NULL, suggestion_support = NULL WHERE id = ?", (category_id, tx_id))
    sync_mirrors(conn, [tx_id])
    if reclassify_after:
        _reclassify(conn)
