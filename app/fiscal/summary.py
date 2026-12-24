"""Onglet « Fiscalité » : fiches de l'année triées par les données et par les réponses gardées dans `tax_marks`."""
import sqlite3
from dataclasses import asdict
from datetime import date

from app.fiscal import facts
from app.fiscal.rules import FRESHNESS, Rules, Topic, freshness

STATUSES = ("done", "not_concerned")


class UnknownTopic(LookupError):
    pass


class UnknownAnswer(ValueError):
    pass


def _source(source) -> dict:
    return {key: value for key, value in asdict(source).items() if key != "id"}


def _topic(topic: Topic, rules: Rules, found: list[dict], operations: list[dict], mark: tuple, today: date) -> dict:
    answer, status = mark
    option = next((o for o in topic.options if o.value == answer), None)      # réponse retirée des règles : ignorée
    group = "nothing" if status == "not_concerned" else option.group if option else topic.group
    return {
        "id": topic.id, "title": topic.title, "group": group, "form": topic.form, "summary": topic.summary,
        "uncertain": topic.uncertain, "warning": topic.warning, "facts": found, "unknown": topic.unknown,
        "check": topic.check, "question": topic.question,
        "options": [{"value": o.value, "label": o.label} for o in topic.options],
        "answer": option.value if option else None, "note": option.note if option else None, "status": status,
        "boxes": [{"code": b.code, "label": b.label} for b in topic.boxes],
        "documents": [asdict(d) for d in topic.documents], "sources": [_source(s) for s in topic.sources],
        "operations": operations, "operations_count": len(operations),
        "operations_total": sum(o["amount"] for o in operations),
        "verified_on": topic.verified_on, "freshness": freshness(rules, topic.verified_on, today)}


def _to_handle(topic: dict) -> bool:
    """Fiche comptée dans l'avancement : une dépense dont rien n'a été repéré n'attend rien de l'utilisateur."""
    return topic["group"] in ("declare", "check") or (topic["group"] == "expenses" and bool(topic["operations"]))


def summary(conn: sqlite3.Connection, rules: Rules, today: date) -> dict:
    year = rules.income_year
    marks = {topic: (answer, status) for topic, answer, status in conn.execute(
        "SELECT topic, answer, status FROM tax_marks WHERE income_year = ?", (year,))}
    spending = facts.expenses(conn, year)
    topics = []
    for topic in rules.topics:
        found = facts.PROBES[topic.applies](conn, year)
        if found is not None:
            topics.append(_topic(topic, rules, found, facts.spotted(topic, spending) if topic.patterns else [],
                                 marks.get(topic.id, (None, None)), today))
    calendar = [{"title": e.title, "when": e.when, "detail": e.detail, "sources": [_source(s) for s in e.sources],
                 "verified_on": e.verified_on} for e in rules.calendar]
    handled = [t for t in topics if _to_handle(t)]
    return {"income_year": year, "declared_in": rules.declared_in, "boxes_from": rules.boxes_from,
            "old_after_days": rules.old_after_days, "topics": topics, "calendar": calendar,
            "progress": {"done": sum(t["status"] == "done" for t in handled), "total": len(handled)},
            "verified_on": min(item["verified_on"] for item in topics),
            "freshness": max((t["freshness"] for t in topics), key=FRESHNESS.index)}


def set_mark(conn: sqlite3.Connection, rules: Rules, topic_id: str, answer: str | None, status: str | None,
             now: str) -> None:
    """Remplace la réponse et l'état d'une fiche ; les deux vides effacent la ligne."""
    topic = next((t for t in rules.topics if t.id == topic_id), None)
    if topic is None:
        raise UnknownTopic(topic_id)
    if answer is not None and answer not in {o.value for o in topic.options}:
        raise UnknownAnswer(answer)
    if answer is None and status is None:
        conn.execute("DELETE FROM tax_marks WHERE income_year = ? AND topic = ?", (rules.income_year, topic_id))
        return
    conn.execute("INSERT INTO tax_marks(income_year, topic, answer, status, updated_at) VALUES (?, ?, ?, ?, ?) "
                 "ON CONFLICT(income_year, topic) DO UPDATE SET answer = excluded.answer, status = excluded.status, "
                 "updated_at = excluded.updated_at", (rules.income_year, topic_id, answer, status, now))
